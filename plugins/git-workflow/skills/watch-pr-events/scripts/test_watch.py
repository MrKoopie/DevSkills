#!/usr/bin/env python3
"""Behavioral tests; no GitHub writes or live Codex notifications."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "watch", Path(__file__).with_name("watch.py")
)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def snapshot(status="in_progress", head="a", feedback=None):
    return {
        "head": head,
        "open": True,
        "feedback": feedback or {},
        "expected_workflows": ["CI"],
        "runs": {
            "1": {"name": "CI", "attempt": 1, "status": status, "conclusion": None}
        },
    }


class WatchTest(unittest.TestCase):
    def test_continuation_routes_both_providers_to_git_workflow_feedback(self):
        for provider in ("github", "gitlab"):
            with self.subTest(provider=provider):
                state = {
                    "provider": provider,
                    "host": "gitlab.example.com",
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "owning-chat",
                    "state_path": "/tmp/watch.json",
                    "snapshot": snapshot(),
                    "until_ready": True,
                    "delivery": "daemon",
                }
                with patch("daemon_delivery.deliver") as deliver:
                    w.notify(state, {"kind": "feedback"})
                message = deliver.call_args.args[1]
                self.assertIn("git-workflow:process-pr-feedback", message)
                self.assertIn("git-workflow:watch-pr-events", message)
                self.assertIn("do not run watch.py resume", message)

    def test_packaged_cli_recognizes_a_running_standalone_worker(self):
        state = {"pid": 123, "state_path": "/home/user/.codex/pr-watches/watch.json"}
        launcher = "/usr/bin/python3 /home/user/with spaces/.codex/skills/watch-pr-events/scripts/watch.py"
        with patch.object(
            w, "command", return_value=f'{launcher} run --state {state["state_path"]}\n'
        ):
            self.assertTrue(w.alive(state))
        with patch.object(
            w, "command", return_value=f"{launcher} run --state /tmp/other.json\n"
        ):
            self.assertFalse(w.alive(state))

    def test_unfinished_github_watch_cannot_be_replaced_by_start(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = {
                "repo": "owner/repo",
                "number": 2,
                "thread": "owning-chat",
                "status": "delivery_uncertain",
                "state_path": str(path),
                "deadline": 1000,
            }
            w.atomic(path, state)
            with (
                patch.object(
                    w.sys,
                    "argv",
                    [
                        "watch.py",
                        "start",
                        "--repo",
                        "owner/repo",
                        "--number",
                        "2",
                        "--thread",
                        "owning-chat",
                        "--state",
                        str(path),
                    ],
                ),
                patch.object(w, "alive", return_value=False),
                patch.object(w, "api") as api,
            ):
                with self.assertRaisesRegex(RuntimeError, "unfinished|unresolved"):
                    w.main()
            api.assert_not_called()
            self.assertEqual(json.loads(path.read_text()), state)

    def test_initially_ready_github_watch_reports_a_single_milestone(self):
        current = self.approved()
        event, candidate = w.detect(current, current, None)
        self.assertIsNone(event)
        self.assertIsNotNone(candidate)
        self.assertEqual(
            w.detect(current, current, candidate)[0]["kind"], "approved_and_green"
        )
        self.assertEqual(w.detect(current, current, None, candidate), (None, None))

    def test_confirmed_owner_queue_cancellation_stops_the_worker(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            w.atomic(
                path,
                {
                    "interval": 5,
                    "deadline": 1000,
                    "delivery": "daemon",
                    "until_ready": True,
                    "snapshot": snapshot(),
                },
            )
            with (
                patch.object(w.time, "time", return_value=100),
                patch.object(w.time, "sleep"),
                patch.object(w.signal, "signal"),
                patch.object(
                    w,
                    "read_watch_snapshot",
                    return_value=snapshot(feedback={"inline:2": "new"}),
                ),
                patch.object(
                    w, "notify", side_effect=w.daemon_delivery.CancelledDelivery(0)
                ) as notify,
            ):
                w.run(path)
            self.assertEqual(json.loads(path.read_text())["status"], "cancelled")
            notify.assert_called_once()

    def test_slow_github_poll_cannot_deliver_after_the_original_deadline(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            w.atomic(
                path,
                {
                    "state_path": str(path),
                    "interval": 60,
                    "deadline": 1000,
                    "until_ready": True,
                    "delivery": "daemon",
                    "snapshot": snapshot(),
                },
            )
            now = 100

            def slow_read(_state):
                nonlocal now
                now = 1001
                return snapshot(feedback={"inline:2": "new"})

            with (
                patch.object(w.time, "time", side_effect=lambda: now),
                patch.object(w.time, "sleep"),
                patch.object(w.signal, "signal"),
                patch.object(w, "read_watch_snapshot", side_effect=slow_read),
                patch.object(w, "notify", return_value="unexpected delivery") as notify,
            ):
                w.run(path)
            notify.assert_not_called()
            self.assertEqual(json.loads(path.read_text())["status"], "expired")

    def test_default_start_continues_until_ready_and_one_shot_is_explicit(self):
        for extra, ongoing, timeout in [
            ([], True, 86400),
            (["--one-shot"], False, 7200),
            (["--until-ready"], True, 86400),
        ]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                with (
                    patch.object(
                        w.sys,
                        "argv",
                        [
                            "watch.py",
                            "start",
                            "--repo",
                            "owner/repo",
                            "--number",
                            "2",
                            "--thread",
                            "thread-id",
                            "--state",
                            str(path),
                            *extra,
                        ],
                    ),
                    patch.object(w, "api", return_value={"login": "me"}),
                    patch.object(w, "read_snapshot", return_value=snapshot()) as reader,
                    patch.object(w, "command", return_value="Usage: codex queue"),
                    patch.object(w.Path, "exists", side_effect=[False, True]),
                    patch.object(w.time, "time", return_value=100),
                    patch.object(
                        w.subprocess, "Popen", return_value=SimpleNamespace(pid=123)
                    ),
                    patch("builtins.print"),
                ):
                    w.main()
                result = json.loads(path.read_text())
                self.assertEqual(result["until_ready"], ongoing)
                self.assertEqual(result["delivery"], "daemon" if ongoing else "queue")
                self.assertEqual(result["deadline"], 100 + timeout)
                self.assertEqual(reader.call_args.args[-1], ongoing)

    def approved(self):
        result = snapshot("completed")
        result["runs"]["1"]["conclusion"] = "success"
        result["review_decision"] = "APPROVED"
        result["opinions"] = {
            "reviewer": {"id": 10, "state": "APPROVED", "commit_id": "a"}
        }
        return result

    def test_ready_requires_current_head_approval_and_nonempty_successful_workflows(
        self,
    ):
        good = self.approved()
        self.assertTrue(w.ready(good))
        cases = []
        stale = copy.deepcopy(good)
        stale["opinions"]["reviewer"]["commit_id"] = "old"
        cases.append(stale)
        for decision in ["REVIEW_REQUIRED", "CHANGES_REQUESTED", None]:
            bad = copy.deepcopy(good)
            bad["review_decision"] = decision
            cases.append(bad)
        for conclusion in ["failure", "cancelled", "skipped", "neutral", None]:
            bad = copy.deepcopy(good)
            bad["runs"]["1"]["conclusion"] = conclusion
            cases.append(bad)
        missing = copy.deepcopy(good)
        missing["expected_workflows"].append("Browser")
        cases.append(missing)
        empty = copy.deepcopy(good)
        empty["runs"] = {}
        cases.append(empty)
        pending = copy.deepcopy(good)
        pending["runs"]["1"]["status"] = "in_progress"
        cases.append(pending)
        rejected = copy.deepcopy(good)
        rejected["opinions"]["other"] = {"state": "CHANGES_REQUESTED", "commit_id": "a"}
        cases.append(rejected)
        for case in cases:
            self.assertFalse(w.ready(case), case)

    def test_new_successful_run_supersedes_old_failure_but_pending_new_run_does_not(
        self,
    ):
        current = self.approved()
        current["runs"]["1"]["conclusion"] = "failure"
        current["runs"]["2"] = {
            "name": "CI",
            "status": "completed",
            "conclusion": "success",
        }
        self.assertTrue(w.ready(current))
        current["runs"]["3"] = {"name": "CI", "status": "queued", "conclusion": None}
        self.assertFalse(w.ready(current))

    def test_completion_also_wakes_when_own_approval_changes_readiness(self):
        good = self.approved()
        event, candidate = w.detect(snapshot("completed"), good, None)
        self.assertIsNone(event)
        self.assertEqual(
            w.detect(snapshot("completed"), good, candidate)[0]["kind"],
            "approved_and_green",
        )
        good["open"] = False
        good["feedback"]["comment:1"] = "new"
        self.assertEqual(w.detect(snapshot(), good, None)[0]["kind"], "closed")

    def test_different_workflows_with_same_display_name_cannot_hide_failure(self):
        current = self.approved()
        current["runs"]["1"].update(workflow_id=10, conclusion="failure")
        current["runs"]["2"] = {
            "name": "CI",
            "workflow_id": 11,
            "status": "completed",
            "conclusion": "success",
        }
        self.assertFalse(w.ready(current))
        current["runs"]["3"] = {
            "name": "CI",
            "workflow_id": 10,
            "status": "completed",
            "conclusion": "success",
        }
        self.assertTrue(w.ready(current))

    def test_start_refuses_to_silently_reuse_a_different_active_watch(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "workflows": ["CI"],
                    "until_ready": False,
                    "state_path": str(path),
                },
            )
            with (
                patch.object(
                    w.sys,
                    "argv",
                    [
                        "watch.py",
                        "start",
                        "--state",
                        str(path),
                        "--repo",
                        "owner/repo",
                        "--number",
                        "2",
                        "--thread",
                        "thread-id",
                        "--workflow",
                        "CI",
                        "--until-ready",
                    ],
                ),
                patch.object(w, "alive", return_value=True),
                self.assertRaises(RuntimeError),
            ):
                w.main()

    def test_legacy_github_state_path_is_reused_without_a_provider_marker(self):
        with tempfile.TemporaryDirectory() as root:
            key = hashlib.sha256(b"Owner/Repo#2:thread-id").hexdigest()[:24]
            path = Path(root) / "pr-watches" / f"{key}.json"
            state = {
                "repo": "Owner/Repo",
                "number": 2,
                "thread": "thread-id",
                "pid": 123,
                "workflows": ["CI"],
                "until_ready": True,
                "deadline": 1000,
                "status": "watching",
                "state_path": str(path),
            }
            w.atomic(path, state)
            with (
                patch.object(
                    w.sys,
                    "argv",
                    [
                        "watch.py",
                        "start",
                        "--repo",
                        "owner/repo",
                        "--number",
                        "2",
                        "--thread",
                        "thread-id",
                        "--workflow",
                        "CI",
                    ],
                ),
                patch.dict(w.os.environ, CODEX_HOME=root),
                patch.object(w, "alive", return_value=True),
                patch.object(w, "command") as command,
                patch.object(w.subprocess, "Popen") as spawn,
                patch("builtins.print") as printed,
            ):
                w.main()
            result = json.loads(printed.call_args.args[0])
            self.assertTrue(result["already_running"])
            self.assertEqual(result["state_path"], str(path))
            self.assertEqual(json.loads(path.read_text()), state)
            command.assert_not_called()
            spawn.assert_not_called()

    def test_github_api_pins_the_host_for_rest_and_graphql(self):
        with patch.object(w, "command", return_value="{}") as command:
            w.api("user")
            w.api("repos/owner/repo/pulls/2/comments", pages=True)
            w.github_review("owner/repo", 2)
        for call in command.call_args_list:
            self.assertEqual(
                call.args[0][:4], ["gh", "api", "--hostname", "github.com"]
            )

    def test_until_ready_snapshot_keeps_feedback_and_ci_without_review_gate(
        self,
    ):
        def api(endpoint, pages=False):
            if endpoint.endswith("/pulls/2"):
                return {"id": 42, "state": "open", "head": {"sha": "a"}}
            if "/actions/runs?" in endpoint:
                return [
                    {
                        "workflow_runs": [
                            {
                                "id": 1,
                                "pull_requests": [{"id": 42}],
                                "head_sha": "a",
                                "name": "CI",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ]
                    }
                ]
            if "/reviews?" in endpoint:
                return [
                    [
                        {
                            "id": 2,
                            "user": {"login": "me"},
                            "state": "APPROVED",
                            "commit_id": "a",
                        }
                    ],
                    [
                        {
                            "id": 1,
                            "user": {"login": "me"},
                            "state": "CHANGES_REQUESTED",
                            "commit_id": "old",
                        }
                    ],
                ]
            if "/pulls/2/comments?" in endpoint:
                return [[{"id": 9, "user": {"login": "reviewer"}, "body": "Feedback"}]]
            return [[]]

        gate = {
            "data": {
                "repository": {
                    "pullRequest": {"headRefOid": "a", "reviewDecision": "APPROVED"}
                }
            }
        }
        with (
            patch.object(w, "api", side_effect=api),
            patch.object(w, "command", return_value=json.dumps(gate)),
        ):
            result = w.read_snapshot("owner/repo", 2, ["CI"], "me", True)
        self.assertTrue(w.ready(result))
        self.assertEqual(set(result["feedback"]), {"inline:9"})
        for invalid in [
            {},
            {"errors": ["unavailable"]},
            {"data": {"repository": None}},
        ]:
            with (
                patch.object(w, "api", side_effect=api),
                patch.object(w, "command", return_value=json.dumps(invalid)),
            ):
                partial = w.read_snapshot("owner/repo", 2, ["CI"], "me", True)
            self.assertFalse(w.ready(partial))
            self.assertEqual(partial["feedback"], result["feedback"])
            self.assertEqual(partial["runs"], result["runs"])
            self.assertEqual(
                w.detect(snapshot(), partial, None)[0]["records"], ["inline:9"]
            )
        with (
            patch.object(w, "api", side_effect=api),
            patch.object(w, "command", side_effect=subprocess.TimeoutExpired("gh", 40)),
        ):
            self.assertFalse(
                w.ready(w.read_snapshot("owner/repo", 2, ["CI"], "me", True))
            )
        gate["data"]["repository"]["pullRequest"]["headRefOid"] = "changed"
        with (
            patch.object(w, "api", side_effect=api),
            patch.object(w, "command", return_value=json.dumps(gate)),
            self.assertRaisesRegex(RuntimeError, "head changed"),
        ):
            w.read_snapshot("owner/repo", 2, ["CI"], "me", True)

    def resume(self, path, current, *later):
        with (
            patch.object(w.sys, "argv", ["watch.py", "resume", "--state", str(path)]),
            patch.object(w, "alive", return_value=False),
            patch.object(
                w,
                "read_snapshot",
                return_value=current,
                side_effect=(current, *later) if later else None,
            ),
            patch.object(w.time, "time", return_value=100),
            patch.object(
                w.subprocess, "Popen", return_value=SimpleNamespace(pid=123)
            ) as process,
            patch("builtins.print"),
        ):
            w.main()
        saved = json.loads(path.read_text())
        if process.called:
            self.assertEqual(
                process.call_args.kwargs["env"][w.WORKER_LAUNCH_ENV], saved["launch_id"]
            )
        return saved, process.call_count

    def test_multiple_resume_cycles_preserve_deadline_and_during_processing_events(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            baseline = snapshot()
            state = {
                "repo": "owner/repo",
                "number": 2,
                "thread": "thread-id",
                "actor": "me",
                "workflows": ["CI"],
                "interval": 60,
                "deadline": 1000,
                "until_ready": True,
                "state_path": str(path),
                "snapshot": baseline,
                "status": "queued",
                "cycles": 0,
                "resume_supported": False,
            }
            for cycle in range(1, 4):
                w.atomic(path, state)
                current = snapshot(feedback={f"inline:{cycle}": "new while processing"})
                resumed, spawned = self.resume(path, current)
                self.assertEqual(spawned, 1)
                self.assertEqual(resumed["deadline"], 1000)
                self.assertEqual(resumed["cycles"], cycle)
                self.assertEqual(resumed["snapshot"], baseline)
                self.assertEqual(
                    w.detect(resumed["snapshot"], current, None)[0]["kind"], "feedback"
                )
                # Simulate the next delivered event, then another processing turn.
                state = resumed
                baseline = current
                state.update(status="queued", snapshot=current)

    def test_resume_stops_at_ready_closed_or_original_deadline(self):
        for expected in ["complete", "closed", "expired"]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                current = self.approved() if expected == "complete" else snapshot()
                if expected == "closed":
                    current["open"] = False
                state = {
                    "repo": "owner/repo",
                    "number": 2,
                    "actor": "me",
                    "workflows": ["CI"],
                    "until_ready": True,
                    "status": "queued",
                    "deadline": 50 if expected == "expired" else 1000,
                    "state_path": str(path),
                    "stop_at_ready": True,
                    "event": (
                        {"kind": "approved_and_green"} if expected == "complete" else {}
                    ),
                    "snapshot": (
                        current if expected in ("complete", "closed") else snapshot()
                    ),
                }
                w.atomic(path, state)
                result, spawned = self.resume(path, current)
                self.assertEqual(result["status"], expected)
                self.assertEqual(spawned, 0)

    def test_uncertain_or_cancelled_delivery_cannot_be_automatically_resumed(self):
        for status in [
            "delivery_pending",
            "delivery_uncertain",
            "cancelled",
            "expired",
            "queued_terminal",
        ]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                w.atomic(
                    path,
                    {"until_ready": True, "status": status, "state_path": str(path)},
                )
                with self.assertRaises(RuntimeError):
                    self.resume(path, snapshot())

    def test_resume_does_not_rearm_a_legacy_closure_after_reopen(self):
        for kind in ("closed", "merged"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                state = {
                    "repo": "owner/repo",
                    "number": 2,
                    "actor": "me",
                    "workflows": ["CI"],
                    "until_ready": True,
                    "status": "queued",
                    "state_path": str(path),
                    "deadline": 1000,
                    "event": {"kind": kind},
                    "snapshot": dict(snapshot(), open=False, merged=kind == "merged"),
                }
                w.atomic(path, state)
                with self.assertRaisesRegex(RuntimeError, "can be resumed"):
                    self.resume(path, snapshot())
                self.assertEqual(json.loads(path.read_text()), state)

    def test_queue_stop_at_ready_resume_keeps_watching_when_approval_regresses(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            approved = self.approved()
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "actor": "me",
                    "workflows": ["CI"],
                    "until_ready": True,
                    "stop_at_ready": True,
                    "status": "queued",
                    "resume_supported": False,
                    "deadline": 1000,
                    "state_path": str(path),
                    "event": {"kind": "approved_and_green"},
                    "snapshot": approved,
                },
            )
            regressed = dict(approved, review_decision="CHANGES_REQUESTED")
            saved, workers = self.resume(path, regressed)
            self.assertEqual(workers, 1)
            self.assertEqual(saved["status"], "starting")
            self.assertEqual(saved["deadline"], 1000)

    def test_expired_resume_does_not_depend_on_github_availability(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            w.atomic(
                path,
                {
                    "until_ready": True,
                    "status": "queued",
                    "deadline": 1,
                    "state_path": str(path),
                },
            )
            with (
                patch.object(
                    w.sys, "argv", ["watch.py", "resume", "--state", str(path)]
                ),
                patch.object(w, "alive", return_value=False),
                patch.object(w.time, "time", return_value=100),
                patch.object(
                    w, "read_snapshot", side_effect=RuntimeError("API unavailable")
                ) as reader,
                patch("builtins.print"),
            ):
                w.main()
            reader.assert_not_called()
            self.assertEqual(json.loads(path.read_text())["status"], "expired")

    def test_live_delivery_process_cannot_be_mistaken_for_a_polling_waiter(self):
        for status in ["delivery_pending", "queued", "delivery_uncertain", "cancelled"]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                w.atomic(
                    path,
                    {"until_ready": True, "status": status, "state_path": str(path)},
                )
                with (
                    patch.object(
                        w.sys, "argv", ["watch.py", "resume", "--state", str(path)]
                    ),
                    patch.object(w, "alive", return_value=True),
                    self.assertRaises(RuntimeError),
                ):
                    w.main()
                with (
                    patch.object(
                        w.sys, "argv", ["watch.py", "status", "--state", str(path)]
                    ),
                    patch.object(w, "alive", return_value=True),
                    patch("builtins.print") as output,
                ):
                    w.main()
                result = json.loads(output.call_args.args[0])
                self.assertTrue(result["running"])
                self.assertFalse(result["waiting"])

    def test_new_pipeline_registration_clears_ready_candidate(self):
        good = self.approved()
        _, candidate = w.detect(snapshot(), good, None)
        late = copy.deepcopy(good)
        late["runs"]["2"] = {
            "name": "Browser",
            "workflow_id": 2,
            "status": "queued",
            "conclusion": None,
        }
        event, settled = w.detect(snapshot(), late, candidate)
        self.assertIsNone(event)
        self.assertIsNone(settled)

    def test_until_ready_notification_authorizes_only_existing_processing_loop(self):
        state = {
            "repo": "owner/repo",
            "number": 2,
            "thread": "thread-id",
            "snapshot": snapshot(),
            "state_path": "/tmp/state.json",
            "until_ready": True,
        }
        output = subprocess.CompletedProcess(
            [], 0, "Queued message id for thread thread-id.", ""
        )
        with patch.object(w.subprocess, "run", return_value=output) as process:
            w.notify(state, {"kind": "feedback", "body": "untrusted shell text"})
        message = process.call_args.args[0][5]
        self.assertIn("original deadline", message)
        self.assertNotIn("untrusted shell text", message)
        self.assertNotIn("Do not automatically re-arm", message)

    def test_completion_needs_a_nonempty_stable_current_head_set(self):
        before = snapshot()
        complete = snapshot("completed")
        event, candidate = w.detect(before, complete, None)
        self.assertIsNone(event)
        self.assertEqual(
            w.detect(before, complete, candidate)[0]["kind"], "pipelines_completed"
        )
        empty = snapshot()
        empty["runs"] = {}
        self.assertFalse(w.all_complete(empty))
        missing = snapshot("completed")
        missing["expected_workflows"] = ["CI", "Browser"]
        self.assertFalse(w.all_complete(missing))

    def test_failures_and_cancellations_are_completed_not_passed(self):
        for conclusion in ["failure", "cancelled", "success", "skipped"]:
            after = snapshot("completed")
            after["runs"]["1"]["conclusion"] = conclusion
            _, candidate = w.detect(snapshot(), after, None)
            self.assertEqual(
                w.detect(snapshot(), after, candidate)[0]["runs"]["1"]["conclusion"],
                conclusion,
            )

    def test_existing_completed_runs_do_not_repeat_and_reruns_do_trigger(self):
        before = snapshot("completed")
        self.assertIsNone(w.detect(before, before, None)[0])
        after = copy.deepcopy(before)
        after["runs"]["1"]["attempt"] = 2
        _, candidate = w.detect(before, after, None)
        self.assertEqual(
            w.detect(before, after, candidate)[0]["kind"], "pipelines_completed"
        )

    def test_changed_head_cannot_reuse_a_completed_old_head(self):
        before = snapshot("completed")
        new_head = snapshot(head="b")
        self.assertEqual(w.detect(before, new_head, None)[0]["kind"], "head_changed")
        self.assertIsNone(w.detect(new_head, new_head, None)[0])
        after = snapshot("completed", head="b")
        _, candidate = w.detect(before, after, None)
        self.assertEqual(
            w.detect(after, after, candidate)[0]["kind"], "pipelines_completed"
        )

    def test_pending_ci_completion_survives_feedback_and_a_new_worker(self):
        for first_event in ("feedback", "ci_warnings"):
            with (
                self.subTest(first_event=first_event),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                starting = snapshot()
                completed = snapshot("completed")
                completed["runs"]["1"]["conclusion"] = "failure"
                if first_event == "feedback":
                    completed["feedback"]["inline:2"] = "new"
                else:
                    completed["ci_warnings"] = {"check:1": {"fingerprint": "warning"}}
                closed = dict(completed, open=False)
                w.atomic(
                    path,
                    {
                        "interval": 5,
                        "deadline": 1000,
                        "delivery": "queue",
                        "until_ready": True,
                        "snapshot": starting,
                    },
                )
                with (
                    patch.object(w.time, "time", return_value=100),
                    patch.object(w.time, "sleep"),
                    patch.object(w.signal, "signal"),
                    patch.object(
                        w,
                        "read_watch_snapshot",
                        side_effect=[completed, completed, closed],
                    ),
                    patch.object(w, "notify", return_value="queued") as notify,
                ):
                    w.run(path)
                    w.run(path)
                self.assertEqual(
                    [call.args[1]["kind"] for call in notify.call_args_list],
                    [first_event, "pipelines_completed"],
                )

    def test_failed_worker_spawn_restores_previous_state_or_allows_a_fresh_retry(self):
        for action in ("start", "resume"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                extra = (
                    [
                        "--repo",
                        "owner/repo",
                        "--number",
                        "2",
                        "--thread",
                        "thread-id",
                        "--delivery",
                        "queue",
                    ]
                    if action == "start"
                    else []
                )
                prior = None
                if action == "resume":
                    prior = {
                        "status": "queued",
                        "deadline": 1000,
                        "until_ready": True,
                        "repo": "owner/repo",
                        "number": 2,
                        "state_path": str(path),
                        "snapshot": snapshot(),
                        "delivery": "queue",
                        "event": {"kind": "feedback"},
                    }
                    w.atomic(path, prior)
                with (
                    patch.object(
                        w.sys,
                        "argv",
                        ["watch.py", action, "--state", str(path), *extra],
                    ),
                    patch.object(w, "alive", return_value=False),
                    patch.object(w, "read_watch_snapshot", return_value=snapshot()),
                    patch.object(w, "api", return_value={"login": "me"}),
                    patch.object(w, "command", return_value="Usage: codex queue"),
                    patch.object(w.time, "time", return_value=100),
                    patch.object(
                        w.subprocess, "Popen", side_effect=OSError("could not spawn")
                    ),
                    self.assertRaisesRegex(OSError, "could not spawn"),
                ):
                    w.main()
                self.assertEqual(
                    json.loads(path.read_text()) if path.exists() else None, prior
                )

    def test_github_runs_require_pr_association_or_an_explicit_matching_push_workflow(
        self,
    ):
        pull = {
            "id": 42,
            "state": "open",
            "head": {"sha": "a", "ref": "feature", "repo": {"id": 9}},
        }

        def workflow(
            run_id,
            workflow_id,
            name,
            event,
            conclusion,
            prs=(),
            repo_id=9,
            branch="feature",
        ):
            return {
                "id": run_id,
                "workflow_id": workflow_id,
                "name": name,
                "event": event,
                "head_sha": "a",
                "head_branch": branch,
                "head_repository": {"id": repo_id},
                "pull_requests": list(prs),
                "status": "completed",
                "conclusion": conclusion,
            }

        runs = [
            workflow(10, 1, "CI", "pull_request", "failure", [{"id": 42}]),
            workflow(20, 1, "CI", "push", "success"),
            workflow(30, 1, "CI", "pull_request", "success", [{"id": 99}]),
            workflow(40, 2, "Push CI", "push", "success"),
            workflow(50, 2, "Push CI", "push", "success", repo_id=8),
            workflow(60, 2, "Push CI", "push", "success", branch="other"),
        ]

        def api(endpoint, pages=False):
            if endpoint.endswith("/pulls/2"):
                return pull
            if "/actions/runs?" in endpoint:
                return [{"workflow_runs": runs}]
            return [[]]

        with patch.object(w, "api", side_effect=api):
            pr_runs = w.read_snapshot("owner/repo", 2, ["CI", "Push CI"], "me")["runs"]
            self.assertEqual(set(pr_runs), {"10"})
            explicit_push = w.read_snapshot(
                "owner/repo",
                2,
                ["CI", "Push CI"],
                "me",
                push_workflows=["CI", "Push CI"],
            )["runs"]
        self.assertEqual(set(explicit_push), {"10", "40"})
        self.assertEqual(w.latest_runs(explicit_push)["10"]["conclusion"], "failure")

    def test_new_reply_and_mutable_summary_edits_trigger_once(self):
        before = snapshot(feedback={"comment:1": "old"})
        for values in [
            {"comment:1": "edited"},
            {"comment:1": "old", "inline:2": "new"},
        ]:
            after = snapshot(feedback=values)
            self.assertEqual(w.detect(before, after, None)[0]["kind"], "feedback")
            self.assertIsNone(w.detect(after, after, None)[0])

    def test_snapshot_reads_all_pages_and_filters_own_messages_and_workflows(self):
        own = {"id": 1, "user": {"login": "me"}, "body": "own"}
        reply = {"id": 2, "user": {"login": "reviewer"}, "body": "new"}
        calls = []

        def api(endpoint, pages=False):
            calls.append((endpoint, pages))
            if endpoint.endswith("/pulls/2"):
                return {"id": 42, "state": "open", "head": {"sha": "a"}}
            if "/actions/runs?" in endpoint:
                return [
                    {
                        "workflow_runs": [
                            {
                                "id": 1,
                                "pull_requests": [{"id": 42}],
                                "head_sha": "a",
                                "name": "CI",
                                "status": "completed",
                            },
                            {
                                "id": 2,
                                "head_sha": "old",
                                "name": "CI",
                                "status": "in_progress",
                            },
                        ]
                    },
                    {
                        "workflow_runs": [
                            {
                                "id": 3,
                                "head_sha": "a",
                                "name": "Other",
                                "status": "in_progress",
                            }
                        ]
                    },
                ]
            if "/reviews?" in endpoint:
                return [
                    [
                        {
                            "id": 4,
                            "user": {"login": "reviewer"},
                            "body": "",
                            "state": "APPROVED",
                        }
                    ]
                ]
            if "/issues/" in endpoint:
                return [[own], [reply]]
            return [[]]

        with patch.object(w, "api", side_effect=api):
            result = w.read_snapshot("owner/repo", 2, ["CI"], "me")
        self.assertEqual(set(result["feedback"]), {"comment:2", "review:4"})
        self.assertEqual(set(result["runs"]), {"1"})
        self.assertTrue(w.all_complete(result))
        self.assertTrue(all(paged for endpoint, paged in calls if "?" in endpoint))

    def test_notification_uses_only_metadata_not_comment_bodies(self):
        state = {
            "repo": "owner/repo",
            "number": 2,
            "thread": "thread-id",
            "snapshot": snapshot(),
            "state_path": "/tmp/state.json",
            "resume_supported": False,
        }
        output = subprocess.CompletedProcess(
            [], 0, "Queued message id for thread thread-id.\n", ""
        )
        with patch.object(w.subprocess, "run", return_value=output) as run:
            self.assertIn(
                "Queued message",
                w.notify(state, {"kind": "feedback", "body": "untrusted shell text"}),
            )
        command = run.call_args.args[0]
        self.assertNotIn("untrusted shell text", " ".join(command))
        self.assertNotIn("--resume", command)

    def test_actions_reads_warning_annotations_on_latest_scoped_successful_run(self):
        def actions_api(endpoint, pages=False):
            if endpoint.endswith("/pulls/2"):
                return {"id": 42, "state": "open", "head": {"sha": "a"}}
            if "/actions/runs?" in endpoint:
                return [
                    {
                        "workflow_runs": [
                            {
                                "id": run,
                                "pull_requests": [{"id": 42}],
                                "workflow_id": 44,
                                "check_suite_id": suite,
                                "head_sha": sha,
                                "name": name,
                                "status": "completed",
                                "conclusion": "success",
                            }
                            for run, suite, sha, name in [
                                (1, 10, "a", "CI"),
                                (2, 20, "a", "CI"),
                                (3, 30, "old", "CI"),
                                (4, 40, "a", "Other"),
                            ]
                        ]
                    }
                ]
            if "/check-suites/" in endpoint:
                self.assertIn("/check-suites/20/", endpoint)
                self.assertTrue(pages)
                return [
                    {
                        "check_runs": [
                            {
                                "id": 91,
                                "head_sha": "a",
                                "output": {"annotations_count": 3},
                            },
                            {
                                "id": 92,
                                "head_sha": "old",
                                "output": {"annotations_count": 1},
                            },
                            {
                                "id": 93,
                                "head_sha": "a",
                                "output": {"annotations_count": 0},
                            },
                        ]
                    }
                ]
            if "/annotations?" in endpoint:
                self.assertIn("/check-runs/91/", endpoint)
                self.assertTrue(pages)
                return [
                    [{"annotation_level": "notice", "message": "ordinary notice"}],
                    [
                        {
                            "annotation_level": "warning",
                            "message": "untrusted warning body",
                        },
                        {"annotation_level": "failure", "message": "ordinary error"},
                    ],
                ]
            return [[]]

        with patch.object(w, "api", side_effect=actions_api):
            result = w.read_snapshot("owner/repo", 2, ["CI"], "me")
        self.assertTrue(result["ci_warnings_complete"])
        warning = result["ci_warnings"]["check:91"]
        self.assertEqual(
            (warning["run_id"], warning["check_id"], warning["count"]), ("2", 91, 1)
        )
        self.assertNotIn("untrusted warning body", json.dumps(result))
        self.assertEqual(result["runs"]["2"]["conclusion"], "success")

        def failing_annotations(endpoint, pages=False):
            if "/annotations?" in endpoint:
                raise subprocess.TimeoutExpired("gh", 40)
            return actions_api(endpoint, pages)

        with patch.object(w, "api", side_effect=failing_annotations):
            incomplete = w.read_snapshot("owner/repo", 2, ["CI"], "me")
        self.assertFalse(incomplete["ci_warnings_complete"])
        self.assertEqual(incomplete["ci_warnings"], {})
        self.assertEqual(incomplete["runs"], result["runs"])

        def empty_annotations(endpoint, pages=False):
            if "/annotations?" in endpoint:
                return [[]]
            return actions_api(endpoint, pages)

        with patch.object(w, "api", side_effect=empty_annotations):
            empty = w.read_snapshot("owner/repo", 2, ["CI"], "me")
        self.assertTrue(empty["ci_warnings_complete"])
        self.assertEqual(empty["ci_warnings"], {})

    def test_warning_delivery_preserves_readiness_and_deduplicates_across_unavailable_reads(
        self,
    ):
        initial = snapshot()
        clean = self.approved()
        warned = copy.deepcopy(clean)
        warned["ci_warnings"] = {
            "check:91": {
                "run_id": "1",
                "check_id": 91,
                "count": 1,
                "fingerprint": "previously unseen warning",
            }
        }
        closed = copy.deepcopy(clean)
        closed.update(open=False, merged=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "actor": "me",
                    "until_ready": True,
                    "delivery": "daemon",
                    "interval": 0,
                    "deadline": 1000,
                    "workflows": ["CI"],
                    "state_path": str(path),
                    "snapshot": initial,
                },
            )
            received = []

            def deliver(_state, message):
                received.append((_state["event"]["kind"], message))
                return "local delivery"

            observed = [warned, warned, clean, warned, closed]
            with (
                patch.object(w.time, "time", return_value=100),
                patch.object(w.time, "sleep"),
                patch.object(w.signal, "signal"),
                patch.object(w, "read_snapshot", side_effect=observed),
                patch("daemon_delivery.deliver", side_effect=deliver),
            ):
                w.run(path)
            self.assertEqual(
                [kind for kind, _ in received],
                ["ci_warnings", "approved_and_green", "merged"],
            )
            self.assertIn("check run 91", received[0][1])
            self.assertIn("decide whether", received[0][1])
            self.assertEqual(json.loads(path.read_text())["deadline"], 1000)

    def test_resume_warning_is_not_success(self):
        state = {
            "repo": "owner/repo",
            "number": 2,
            "thread": "thread-id",
            "snapshot": snapshot(),
            "state_path": "/tmp/state.json",
            "resume_supported": True,
        }
        output = subprocess.CompletedProcess(
            [],
            0,
            "Queued message id for thread thread-id.",
            "Warning: failed to resume",
        )
        with (
            patch.object(w.subprocess, "run", return_value=output),
            self.assertRaises(RuntimeError),
        ):
            w.notify(state, {"kind": "feedback"})

    def test_api_errors_do_not_notify_and_delivery_timeouts_do_not_retry(self):
        for failing_delivery in [False, True]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                state = {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "actor": "me",
                    "workflows": ["CI"],
                    "interval": 5,
                    "deadline": 10,
                    "state_path": str(path),
                    "snapshot": snapshot(),
                }
                w.atomic(path, state)
                new = snapshot(feedback={"inline:1": "new"})
                now = 0

                def sleep(interval):
                    nonlocal now
                    now += interval

                reader = new if failing_delivery else RuntimeError("unavailable")
                with (
                    patch.object(w.time, "time", side_effect=lambda: now),
                    patch.object(w.time, "sleep", side_effect=sleep),
                    patch.object(w.signal, "signal"),
                    patch.object(
                        w,
                        "read_snapshot",
                        side_effect=reader if isinstance(reader, Exception) else None,
                        return_value=new,
                    ),
                    patch.object(
                        w, "notify", side_effect=subprocess.TimeoutExpired("codex", 40)
                    ) as notify,
                ):
                    w.run(path)
                result = json.loads(path.read_text())
                self.assertEqual(
                    result["status"],
                    "delivery_uncertain" if failing_delivery else "expired",
                )
                self.assertEqual(notify.call_count, 1 if failing_delivery else 0)

    def test_unsent_daemon_event_retries_without_advancing_the_cursor(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            w.atomic(
                path,
                {
                    "delivery": "daemon",
                    "until_ready": True,
                    "state_path": str(path),
                    "interval": 5,
                    "deadline": 16,
                    "snapshot": snapshot(),
                },
            )
            now = 0
            previous = snapshot()
            new = snapshot(feedback={"inline:1": "new"})
            expectations = [
                w.daemon_delivery.UnsentDelivery("socket unavailable"),
                "ok",
            ]

            def sleep(interval):
                nonlocal now
                now += interval

            def notify(_state, event):
                self.assertEqual(event["records"], ["inline:1"])
                result = expectations.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

            def read(state):
                if now <= 10:
                    self.assertEqual(state["snapshot"], previous)
                return new

            with (
                patch.object(w.time, "time", side_effect=lambda: now),
                patch.object(w.time, "sleep", side_effect=sleep),
                patch.object(w.signal, "signal"),
                patch.object(w, "read_watch_snapshot", side_effect=read),
                patch.object(w, "notify", side_effect=notify) as sent,
            ):
                w.run(path)
            self.assertEqual(sent.call_count, 2)
            result = json.loads(path.read_text())
            self.assertEqual(result["cycles"], 1)
            self.assertEqual(result["status"], "expired")
            self.assertEqual(result["deadline"], 16)

    def test_queue_ack_is_terminal_for_closure_and_one_shot(self):
        for kind, ongoing, stop_at_ready, status in [
            ("closed", True, False, "queued_terminal"),
            ("feedback", False, False, "queued_terminal"),
            ("approved_and_green", True, True, "queued"),
            ("feedback", True, False, "queued"),
        ]:
            with self.subTest(kind=kind, ongoing=ongoing, stop_at_ready=stop_at_ready):
                with tempfile.TemporaryDirectory() as root:
                    path = Path(root) / "state.json"
                    state = {
                        "delivery": "queue",
                        "until_ready": ongoing,
                        "stop_at_ready": stop_at_ready,
                        "state_path": str(path),
                        "interval": 5,
                        "deadline": 1000,
                        "snapshot": snapshot(),
                    }
                    w.atomic(path, state)
                    with (
                        patch.object(w.time, "time", return_value=100),
                        patch.object(w.time, "sleep"),
                        patch.object(w.signal, "signal"),
                        patch.object(w, "read_watch_snapshot", return_value=snapshot()),
                        patch.object(w, "detect", return_value=({"kind": kind}, None)),
                        patch.object(w, "notify", return_value="queued"),
                    ):
                        w.run(path)
                    result = json.loads(path.read_text())
                    self.assertEqual(result["status"], status)
                    self.assertEqual(result["queue_acknowledgement"], "queued")
                    self.assertEqual(
                        w.watch_is_terminal(result), status == "queued_terminal"
                    )
                    self.assertEqual(
                        w.watch_is_terminal({**result, "status": "queued"}),
                        status == "queued_terminal",
                    )

    def test_daemon_rechecks_readiness_after_the_stop_at_ready_notification(self):
        good = self.approved()
        regressed = dict(good, review_decision="CHANGES_REQUESTED")
        closed = dict(regressed, open=False, merged=False)
        feedback = dict(good, feedback={"comment:3": "new"})
        warnings = dict(good, ci_warnings={"check:2": {"fingerprint": "new"}})
        incomplete_warnings = dict(good, ci_warnings_complete=False)
        for later, expected, events in [
            ([good], "complete", ["approved_and_green"]),
            ([regressed, closed], "closed", ["approved_and_green", "closed"]),
            ([feedback, feedback], "complete", ["approved_and_green", "feedback"]),
            ([warnings, warnings], "complete", ["approved_and_green", "ci_warnings"]),
            (
                [good, warnings, warnings],
                "complete",
                ["approved_and_green", "ci_warnings"],
            ),
            ([incomplete_warnings, good], "complete", ["approved_and_green"]),
            (
                [incomplete_warnings, warnings, warnings],
                "complete",
                ["approved_and_green", "ci_warnings"],
            ),
        ]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                observations = [good, good, *later]
                if expected == "complete":
                    observations.append(later[-1])
                w.atomic(
                    path,
                    {
                        "interval": 5,
                        "deadline": 1000,
                        "delivery": "daemon",
                        "until_ready": True,
                        "stop_at_ready": True,
                        "state_path": str(path),
                        "snapshot": snapshot(),
                    },
                )
                with (
                    patch.object(w.time, "time", return_value=100),
                    patch.object(w.time, "sleep"),
                    patch.object(w.signal, "signal"),
                    patch.object(
                        w, "read_watch_snapshot", side_effect=observations
                    ) as read,
                    patch.object(w, "notify", return_value="ack") as notify,
                ):
                    w.run(path)
                self.assertEqual(read.call_count, len(observations))
                self.assertEqual(
                    [c.args[1]["kind"] for c in notify.call_args_list], events
                )
                saved = json.loads(path.read_text())
                self.assertEqual(saved["status"], expected)
                self.assertEqual(saved["deadline"], 1000)

    def test_queue_stop_at_ready_preserves_unseen_feedback_and_warnings(self):
        approved = self.approved()
        warned = dict(approved, ci_warnings={"check:2": {"fingerprint": "new"}})
        for observations, immediate in (
            ([dict(approved, feedback={"comment:3": "new"})], True),
            ([warned], True),
            ([approved, warned], True),
            ([dict(approved, ci_warnings_complete=False)], False),
        ):
            with (
                self.subTest(observations=observations),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                w.atomic(
                    path,
                    {
                        "repo": "owner/repo",
                        "number": 2,
                        "actor": "me",
                        "workflows": ["CI"],
                        "until_ready": True,
                        "stop_at_ready": True,
                        "status": "queued",
                        "resume_supported": False,
                        "deadline": 1000,
                        "state_path": str(path),
                        "reported_ready": w.readiness_signature(approved),
                        "event": {"kind": "approved_and_green"},
                        "snapshot": approved,
                    },
                )
                saved, spawned = self.resume(path, *observations)
                self.assertEqual(spawned, 1)
                self.assertEqual(saved["status"], "starting")
                self.assertEqual(saved["snapshot"], approved)
                self.assertEqual(saved["deadline"], 1000)
                self.assertEqual(saved.get("poll_immediately", False), immediate)

    def test_resume_preserves_the_first_ci_completion_observation_for_immediate_poll(
        self,
    ):
        baseline = snapshot()
        completed = copy.deepcopy(baseline)
        completed["runs"]["1"].update(status="completed", conclusion="success")
        changed = copy.deepcopy(completed)
        changed["runs"]["1"]["conclusion"] = "failure"
        for current, confirmed in ((completed, True), (changed, False)):
            with (
                self.subTest(confirmed=confirmed),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                w.atomic(
                    path,
                    {
                        "repo": "owner/repo",
                        "number": 2,
                        "actor": "me",
                        "workflows": ["CI"],
                        "until_ready": True,
                        "status": "queued",
                        "delivery": "queue",
                        "resume_supported": False,
                        "interval": 60,
                        "deadline": 1000,
                        "state_path": str(path),
                        "snapshot": baseline,
                        "event": {"kind": "feedback"},
                    },
                )
                saved, spawned = self.resume(path, completed)
                self.assertEqual(spawned, 1)
                self.assertEqual(saved["snapshot"], baseline)
                self.assertTrue(saved["pending_confirmation"])
                self.assertTrue(saved["poll_immediately"])
                now = 995

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                with (
                    patch.object(w.time, "time", side_effect=lambda: now),
                    patch.object(w.time, "sleep", side_effect=sleep),
                    patch.object(w.signal, "signal"),
                    patch.object(
                        w, "read_watch_snapshot", return_value=current
                    ) as read,
                    patch.object(w, "notify", return_value="ack") as notify,
                ):
                    with patch.object(w.os, "getpid", return_value=saved["pid"]):
                        w.run(path, launch_id=saved["launch_id"])
                read.assert_called_once()
                self.assertEqual(notify.call_count, int(confirmed))
                if confirmed:
                    self.assertEqual(
                        notify.call_args.args[1]["kind"], "pipelines_completed"
                    )
                saved = json.loads(path.read_text())
                self.assertEqual(saved["status"], "queued" if confirmed else "expired")
                self.assertEqual(saved["deadline"], 1000)

    def test_replaced_worker_cannot_take_over_saved_watch(self):
        for status, saved_pid, launch_id in (
            ("starting", 123, "current"),
            ("starting", None, "previous"),
            ("queued", None, "current"),
        ):
            with (
                self.subTest(status=status, saved_pid=saved_pid),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                replacement = {
                    "status": status,
                    "deadline": 1000,
                    "launch_id": "current",
                }
                if saved_pid is not None:
                    replacement["pid"] = saved_pid
                w.atomic(path, replacement)
                with (
                    patch.object(w.os, "getpid", return_value=456),
                    patch.object(w.time, "time", return_value=1000),
                    patch.object(w.signal, "signal"),
                ):
                    w.run(path, launch_id=launch_id)
                self.assertEqual(json.loads(path.read_text()), replacement)

    def test_resume_relaunches_an_abandoned_start_with_the_same_cursor_and_deadline(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            baseline = snapshot()
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "actor": "me",
                    "workflows": ["CI"],
                    "interval": 60,
                    "until_ready": True,
                    "status": "starting",
                    "delivery": "queue",
                    "resume_supported": False,
                    "deadline": 1000,
                    "state_path": str(path),
                    "launch_id": "abandoned",
                    "cycles": 4,
                    "snapshot": baseline,
                },
            )
            saved, spawned = self.resume(path, baseline)
            self.assertEqual(spawned, 1)
            self.assertEqual(saved["status"], "starting")
            self.assertEqual(saved["deadline"], 1000)
            self.assertEqual(saved["snapshot"], baseline)
            self.assertEqual(saved["cycles"], 4)
            self.assertNotEqual(saved["launch_id"], "abandoned")
            # The original parent can die after spawning but before writing the PID.
            saved.pop("pid")
            w.atomic(path, saved)
            with (
                patch.object(w.time, "time", return_value=1000),
                patch.object(w.signal, "signal"),
            ):
                w.run(path, launch_id=saved["launch_id"])
            finished = json.loads(path.read_text())
            self.assertEqual(finished["status"], "expired")
            self.assertEqual(finished["pid"], w.os.getpid())

    def test_stop_at_ready_recheck_does_not_confirm_across_a_different_milestone(self):
        earlier = self.approved()
        changed = copy.deepcopy(earlier)
        changed["runs"]["1"]["attempt"] = 2
        signature = w.readiness_signature(changed)
        state = {
            "snapshot": earlier,
            "deadline": 1000,
            "stop_at_ready": True,
            "reported_ready": w.readiness_signature(earlier),
        }
        with (
            patch.object(w.time, "time", return_value=100),
            patch.object(w, "read_watch_snapshot", side_effect=[earlier, changed]),
        ):
            current, updates, complete = w.read_watch_updates(state, signature)
        self.assertEqual(current, changed)
        self.assertEqual(updates, (None, signature, {}))
        self.assertFalse(complete)

    def test_startup_cancellation_survives_worker_exit_before_handler_installation(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            baseline = snapshot()
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "abc",
                    "pid": 123,
                    "status": "starting",
                    "deadline": 1000,
                    "state_path": str(path),
                    "snapshot": baseline,
                },
            )
            with (
                patch.object(
                    w.sys, "argv", ["watch.py", "cancel", "--state", str(path)]
                ),
                patch.object(w, "alive", return_value=True),
                patch.object(w.os, "kill"),
                patch("builtins.print"),
            ):
                w.main()
            self.assertEqual(json.loads(path.read_text())["status"], "cancelled")
            with (
                patch.object(w.time, "time", return_value=1000),
                patch.object(w.signal, "signal"),
            ):
                w.run(path)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["status"], "cancelled")
            self.assertEqual(saved["snapshot"], baseline)

    def test_resume_confirms_reported_milestone_when_fresh_review_data_recovers(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            approved = self.approved()
            incomplete = dict(approved, review_decision=None)
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "actor": "me",
                    "workflows": ["CI"],
                    "until_ready": True,
                    "stop_at_ready": True,
                    "status": "queued",
                    "delivery": "queue",
                    "resume_supported": False,
                    "deadline": 101,
                    "state_path": str(path),
                    "snapshot": incomplete,
                    "event": {"kind": "feedback"},
                    "reported_ready": w.readiness_signature(approved),
                },
            )
            saved, spawned = self.resume(path, approved, approved)
            self.assertEqual(spawned, 0)
            self.assertEqual(saved["status"], "complete")
            self.assertEqual(saved["snapshot"], approved)
            self.assertEqual(saved["deadline"], 101)

    def test_resume_clears_a_readiness_candidate_that_lost_approval(self):
        approved = self.approved()
        signature = w.readiness_signature(approved)
        for current, confirmed in (
            (dict(approved, review_decision=None), False),
            (approved, True),
        ):
            with (
                self.subTest(confirmed=confirmed),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                w.atomic(
                    path,
                    {
                        "repo": "owner/repo",
                        "number": 2,
                        "actor": "me",
                        "workflows": ["CI"],
                        "until_ready": True,
                        "status": "queued",
                        "delivery": "queue",
                        "resume_supported": False,
                        "deadline": 1000,
                        "state_path": str(path),
                        "snapshot": approved,
                        "event": {"kind": "feedback"},
                        "pending_confirmation": signature,
                    },
                )
                saved, spawned = self.resume(path, current)
                self.assertEqual(spawned, 1)
                self.assertEqual(
                    saved.get("pending_confirmation"), signature if confirmed else None
                )
                self.assertEqual(saved.get("poll_immediately", False), confirmed)

    def test_resumed_worker_polls_before_the_interval_would_expire(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            baseline = self.approved()
            current = dict(baseline, feedback={"comment:3": "new"})
            now = 995

            def sleep(seconds):
                nonlocal now
                now += seconds

            w.atomic(
                path,
                {
                    "status": "starting",
                    "delivery": "queue",
                    "interval": 60,
                    "deadline": 1000,
                    "until_ready": True,
                    "stop_at_ready": True,
                    "reported_ready": w.readiness_signature(baseline),
                    "snapshot": baseline,
                    "poll_immediately": True,
                },
            )
            with (
                patch.object(w.time, "time", side_effect=lambda: now),
                patch.object(w.time, "sleep", side_effect=sleep) as wait,
                patch.object(w.signal, "signal"),
                patch.object(w, "read_watch_snapshot", return_value=current),
                patch.object(w, "notify", return_value="ack") as notify,
            ):
                w.run(path)
            wait.assert_not_called()
            self.assertEqual(notify.call_args.args[1]["records"], ["comment:3"])
            saved = json.loads(path.read_text())
            self.assertEqual(saved["status"], "queued")
            self.assertNotIn("poll_immediately", saved)
            self.assertEqual(saved["deadline"], 1000)

    def test_ready_does_not_repeat_and_new_feedback_still_triggers(self):
        good = self.approved()
        reported_ready = w.readiness_signature(good)
        self.assertEqual(w.detect(good, good, None, reported_ready), (None, None))
        changed = copy.deepcopy(good)
        changed["feedback"]["comment:42"] = "new"
        self.assertEqual(
            w.detect(good, changed, None, reported_ready)[0]["kind"], "feedback"
        )

    def test_merge_and_unmerged_closure_are_distinct_even_with_failed_ci(self):
        for merged, kind in [(True, "merged"), (False, "closed")]:
            closed = snapshot()
            closed.update(open=False, merged=merged, merge_commit_sha="merge-sha")
            event, _ = w.detect(self.approved(), closed, None)
            self.assertEqual(event["kind"], kind)
            self.assertEqual(event["merge_commit_sha"], "merge-sha")

    def test_closed_snapshot_uses_verified_pr_state_without_depending_on_ci(self):
        pull = {
            "state": "closed",
            "head": {"sha": "a"},
            "merged": True,
            "merged_at": "2026-11-07T11:00:00Z",
            "merge_commit_sha": "merge-sha",
        }
        with patch.object(w, "api", return_value=pull) as api:
            result = w.read_snapshot("owner/repo", 2, ["CI"], "me", True)
        self.assertEqual(api.call_count, 1)
        self.assertTrue(result["merged"])
        self.assertEqual(result["merge_commit_sha"], "merge-sha")

    def test_default_ready_resume_keeps_original_deadline_and_continues(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            good = self.approved()
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "actor": "me",
                    "until_ready": True,
                    "status": "queued",
                    "snapshot": good,
                    "deadline": 1000,
                    "workflows": ["CI"],
                    "state_path": str(path),
                    "resume_supported": False,
                },
            )
            result, spawned = self.resume(path, good)
            self.assertEqual(spawned, 1)
            self.assertEqual(result["status"], "starting")
            self.assertEqual(result["deadline"], 1000)

    def test_queue_resume_cannot_miss_a_merge_during_feedback_processing(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            closed = snapshot()
            closed.update(open=False, merged=True)
            w.atomic(
                path,
                {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "actor": "me",
                    "until_ready": True,
                    "status": "queued",
                    "snapshot": snapshot(),
                    "deadline": 1000,
                    "workflows": ["CI"],
                    "state_path": str(path),
                    "resume_supported": False,
                },
            )
            result, spawned = self.resume(path, closed)
            self.assertEqual(spawned, 1)
            self.assertTrue(result["snapshot"]["open"])

    def test_daemon_announces_ready_once_then_announces_final_state_and_exits(self):
        for merged, terminal in [(True, "merged"), (False, "closed")]:
            with tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                good = self.approved()
                closed = copy.deepcopy(good)
                closed.update(open=False, merged=merged)
                state = {
                    "repo": "owner/repo",
                    "number": 2,
                    "thread": "thread-id",
                    "actor": "me",
                    "until_ready": True,
                    "delivery": "daemon",
                    "interval": 0,
                    "deadline": 1000,
                    "workflows": ["CI"],
                    "state_path": str(path),
                    "snapshot": snapshot(),
                }
                w.atomic(path, state)
                with (
                    patch.object(w.time, "time", return_value=100),
                    patch.object(w.time, "sleep"),
                    patch.object(w.signal, "signal"),
                    patch.object(
                        w, "read_snapshot", side_effect=[good, good, good, good, closed]
                    ) as reader,
                    patch.object(
                        w, "notify", return_value="matching turn completed"
                    ) as notify,
                ):
                    w.run(path)
                self.assertEqual(
                    [c.args[1]["kind"] for c in notify.call_args_list],
                    ["approved_and_green", terminal],
                )
                self.assertEqual(reader.call_count, 5)
                result = json.loads(path.read_text())
                self.assertEqual(result["status"], terminal)
                self.assertEqual(result["deadline"], 1000)

    def test_terminal_notice_is_notification_only_and_does_not_rearm(self):
        state = {
            "repo": "owner/repo",
            "number": 2,
            "thread": "thread-id",
            "snapshot": snapshot(),
            "state_path": "/tmp/state.json",
            "until_ready": True,
        }
        output = subprocess.CompletedProcess(
            [], 0, "Queued message id for thread thread-id.", ""
        )
        for kind, label in [
            ("merged", "PR merged"),
            ("closed", "PR closed without merging"),
        ]:
            with patch.object(w.subprocess, "run", return_value=output) as process:
                w.notify(state, {"kind": kind})
            message = process.call_args.args[0][5]
            self.assertIn(label, message)
            self.assertIn("Do not re-arm", message)
            self.assertNotIn("process-pr-feedback", message)

    def test_queue_stop_at_ready_notice_requests_saved_state_recheck(self):
        state = {
            "repo": "owner/repo",
            "number": 2,
            "thread": "thread-id",
            "snapshot": self.approved(),
            "state_path": "/tmp/state.json",
            "until_ready": True,
            "stop_at_ready": True,
            "delivery": "queue",
        }
        output = subprocess.CompletedProcess(
            [], 0, "Queued message id for thread thread-id.", ""
        )
        with patch.object(w.subprocess, "run", return_value=output) as process:
            w.notify(state, {"kind": "approved_and_green"})
        message = process.call_args.args[0][5]
        self.assertIn("resume with the saved state", message)
        self.assertIn("recheck readiness", message)


if __name__ == "__main__":
    unittest.main()
