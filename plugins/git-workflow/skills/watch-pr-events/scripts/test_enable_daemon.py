"""Migration contracts: never stop a process that may already be delivering."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import enable_daemon as m
from state_io import delivery_guard


class MigrationTest(unittest.TestCase):
    def state(self, path):
        state = dict(
            repo="owner/repo",
            number=2,
            thread="abc",
            until_ready=True,
            deadline=99999999999,
            snapshot={"head": "a"},
            status="watching",
            handoff_protocol=1,
            pid=123,
            state_path=str(path),
        )
        m.watch.atomic(path, state)
        return state

    def daemon(self):
        return {"thread": {"id": "abc", "path": "rollout"}}

    def test_cli_socket_uses_codex_home_unless_explicitly_overridden(self):
        for extra, expected in (
            ([], "/custom/codex/app-server-control/app-server-control.sock"),
            (["--daemon-socket", "/explicit.sock"], "/explicit.sock"),
        ):
            with (
                patch.dict(m.os.environ, CODEX_HOME="/custom/codex"),
                patch.object(
                    m.os.sys,
                    "argv",
                    ["enable_daemon.py", "--state", "/tmp/state.json", *extra],
                ),
                patch.object(m, "prepare") as prepare,
                patch.object(m.os, "execv"),
            ):
                m.main()
            self.assertEqual(prepare.call_args.args[1], expected)

    def test_delivery_started_during_capability_check_is_not_killed_or_overwritten(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)

            def capability(*args):
                state.update(status="delivery_pending", event={"kind": "feedback"})
                m.watch.atomic(path, state)
                return self.daemon()

            with (
                patch.object(m, "RPC") as rpc,
                patch.object(m.os, "kill") as kill,
                patch.object(m.watch, "alive", return_value=True),
            ):
                rpc.return_value.call.side_effect = capability
                with self.assertRaises(RuntimeError):
                    m.prepare(path, "local", True)
            kill.assert_not_called()
            self.assertEqual(json.loads(path.read_text()), state)

    def test_delivery_lock_prevents_migration_even_before_state_transition(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)
            with (
                delivery_guard(path),
                patch.object(m, "RPC") as rpc,
                patch.object(m.os, "kill") as kill,
            ):
                rpc.return_value.call.return_value = self.daemon()
                with self.assertRaisesRegex(RuntimeError, "Delivery is in progress"):
                    m.prepare(path, "local", True)
            kill.assert_not_called()
            self.assertEqual(json.loads(path.read_text()), state)

    def test_legacy_terminal_queue_cannot_be_migrated(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)
            state.update(status="queued", event={"kind": "closed"})
            m.watch.atomic(path, state)
            with (
                patch.object(m, "RPC") as rpc,
                self.assertRaisesRegex(RuntimeError, "model-free waiter"),
            ):
                m.prepare(path, "local")
            rpc.assert_not_called()
            self.assertEqual(json.loads(path.read_text()), state)

    def test_remote_queue_waiter_is_not_stopped_or_rewritten(self):
        for remote_during_check in (False, True):
            with self.subTest(remote_during_check=remote_during_check):
                with tempfile.TemporaryDirectory() as root:
                    path = Path(root) / "state.json"
                    state = self.state(path)
                    state.update(delivery="queue", remote="remote-host")
                    if not remote_during_check:
                        m.watch.atomic(path, state)

                    def capability(*args):
                        if remote_during_check:
                            m.watch.atomic(path, state)
                        return self.daemon()

                    with (
                        patch.object(m, "RPC") as rpc,
                        patch.object(m.os, "kill") as kill,
                        patch.object(
                            m.watch, "alive", side_effect=[True, False, False]
                        ),
                    ):
                        rpc.return_value.call.side_effect = capability
                        with self.assertRaisesRegex(RuntimeError, "remote"):
                            m.prepare(path, "local")
                    kill.assert_not_called()
                    self.assertEqual(json.loads(path.read_text()), state)

    def test_verified_waiter_stops_before_migration_preserving_cursor_and_deadline(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)

            def stopped(*args):
                state["status"] = "cancelled"
                m.watch.atomic(path, state)

            with (
                patch.object(m, "RPC") as rpc,
                patch.object(m.os, "kill", side_effect=stopped) as kill,
                patch.object(m.watch, "alive", side_effect=[True, False, False]),
            ):
                rpc.return_value.call.return_value = self.daemon()
                m.prepare(path, "local", True)
            kill.assert_called_once_with(123, m.signal.SIGTERM)
            migrated = json.loads(path.read_text())
            self.assertEqual(migrated["deadline"], state["deadline"])
            self.assertEqual(migrated["snapshot"], state["snapshot"])
            self.assertEqual(migrated["status"], "queued")
            self.assertTrue(migrated["canary"])

    def test_interrupted_migration_can_be_retried_without_reviving_cancelled_watch(
        self,
    ):
        for cancelled in (False, True):
            with (
                self.subTest(cancelled=cancelled),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "state.json"
                state = self.state(path)

                def interrupted_after_waiter_stopped(*args):
                    state.update(status="cancelled", snapshot={"head": "newer"})
                    m.watch.atomic(path, state)
                    raise KeyboardInterrupt

                with (
                    patch.object(m, "RPC") as rpc,
                    patch.object(
                        m.os, "kill", side_effect=interrupted_after_waiter_stopped
                    ),
                    patch.object(m.watch, "alive", return_value=True),
                ):
                    rpc.return_value.call.return_value = self.daemon()
                    with self.assertRaises(KeyboardInterrupt):
                        m.prepare(path, "local", True)

                with (
                    patch.object(m, "RPC") as rpc,
                    patch.object(m.os, "kill") as kill,
                    patch.object(m.watch, "alive", return_value=False),
                ):
                    rpc.return_value.call.return_value = self.daemon()
                    if cancelled:
                        with (
                            patch.object(
                                m.os.sys,
                                "argv",
                                ["watch.py", "cancel", "--state", str(path)],
                            ),
                            redirect_stdout(io.StringIO()),
                        ):
                            m.watch.main()
                        with self.assertRaisesRegex(RuntimeError, "model-free waiter"):
                            m.prepare(path, "local", True)
                    else:
                        m.prepare(path, "local", True)
                    kill.assert_not_called()

                recovered = json.loads(path.read_text())
                self.assertEqual(recovered["deadline"], state["deadline"])
                self.assertEqual(recovered["snapshot"], {"head": "newer"})
                if cancelled:
                    self.assertEqual(recovered["status"], "cancelled")
                else:
                    self.assertEqual(recovered["status"], "queued")
                    self.assertEqual(recovered["delivery"], "daemon")
                    self.assertTrue(recovered["canary"])

    def test_migration_rejects_a_waiter_with_cancellation_already_requested(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)
            with (
                patch.object(m, "RPC") as rpc,
                patch.object(m.os, "kill") as kill,
                patch.object(m.watch, "alive", return_value=True),
                patch.object(
                    m.os.sys, "argv", ["watch.py", "cancel", "--state", str(path)]
                ),
                redirect_stdout(io.StringIO()),
            ):
                rpc.return_value.call.return_value = self.daemon()
                m.watch.main()
                kill.assert_called_once_with(123, m.signal.SIGTERM)
                self.assertEqual(json.loads(path.read_text()), state)
                with self.assertRaisesRegex(RuntimeError, "cancellation was requested"):
                    m.prepare(path, "local", True)
                kill.assert_called_once_with(123, m.signal.SIGTERM)

    def test_rerun_after_migration_was_saved_before_resuming(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            baseline = self.state(path)
            argv = [
                "enable_daemon.py",
                "--state",
                str(path),
                "--daemon-socket",
                "local",
            ]
            with (
                patch.object(m, "RPC") as rpc,
                patch.object(m.watch, "alive", return_value=False),
                patch.object(m.os.sys, "argv", argv),
                patch.object(
                    m.os, "execv", side_effect=[KeyboardInterrupt, None]
                ) as resume,
            ):
                rpc.return_value.call.return_value = self.daemon()
                with self.assertRaises(KeyboardInterrupt):
                    m.main()
                prepared = json.loads(path.read_text())
                self.assertEqual(prepared["status"], "queued")
                self.assertEqual(prepared["delivery"], "daemon")
                m.main()
            resumed = json.loads(path.read_text())
            self.assertEqual(resumed["deadline"], baseline["deadline"])
            self.assertEqual(resumed["snapshot"], baseline["snapshot"])
            self.assertEqual(resume.call_count, 2)
            self.assertEqual(
                resume.call_args.args[1][-3:], ["resume", "--state", str(path)]
            )

    def test_legacy_live_waiter_requires_manual_stop_and_inspection(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = self.state(path)
            state.pop("handoff_protocol")
            m.watch.atomic(path, state)
            with (
                patch.object(m, "RPC") as rpc,
                patch.object(m.os, "kill") as kill,
                patch.object(m.watch, "alive", return_value=True),
            ):
                rpc.return_value.call.return_value = self.daemon()
                with self.assertRaisesRegex(
                    RuntimeError, "lacks delivery synchronization"
                ):
                    m.prepare(path, "local")
            kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
