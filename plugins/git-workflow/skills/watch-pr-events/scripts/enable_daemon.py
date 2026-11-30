"""Explicitly migrate one authorized watch without racing an active delivery."""

import argparse
import fcntl
import json
import os
import signal
import time
from pathlib import Path

import watch
from host_rpc import RPC
from state_io import delivery_guard


def eligible(state):
    if state.get("remote"):
        raise RuntimeError("Cannot migrate a remote queue watch to the local daemon")
    if (
        not state.get("until_ready")
        or state["status"] not in ("starting", "watching", "queued")
        or watch.watch_is_terminal(state)
    ):
        raise RuntimeError(
            "Watch is not a model-free waiter or inspected delivered watch"
        )
    if time.time() >= state["deadline"]:
        raise RuntimeError("Original deadline expired")


def recover_interrupted_migration(state, journal, daemon_socket, canary):
    try:
        intent = json.loads(journal.read_text())
    except FileNotFoundError:
        return state
    if intent.get("watch") != watch.watch_instance(state):
        return state
    if intent.get("cancel_requested"):
        raise RuntimeError("Watch cancellation was requested")
    if (
        state["status"] == "cancelled"
        and intent.get("daemon_socket") == daemon_socket
        and intent.get("canary") == canary
    ):
        return dict(state, status="watching")
    return state


def prepare(path, daemon_socket, canary=False):
    path = Path(path).resolve()
    journal = path.with_suffix(".migration.json")
    state = recover_interrupted_migration(
        json.loads(path.read_text()), journal, daemon_socket, canary
    )
    eligible(state)
    rpc = RPC(daemon_socket)
    try:
        thread = rpc.call(
            "thread/read", {"threadId": state["thread"], "includeTurns": False}
        )["thread"]
        if thread["id"] != state["thread"] or not thread.get("path"):
            raise RuntimeError("Wrong daemon thread")
    finally:
        rpc.close()
    # The capability check can take time. Revalidate under both control and
    # delivery locks; the watcher holds the latter through notify and receipt.
    with path.with_suffix(".lock").open("a") as control:
        fcntl.flock(control, fcntl.LOCK_EX)
        with delivery_guard(path, blocking=False):
            current = json.loads(path.read_text())
            if (
                watch.watch_target(current) != watch.watch_target(state)
                or current["deadline"] != state["deadline"]
            ):
                raise RuntimeError("Watch changed during migration")
            state = recover_interrupted_migration(
                current, journal, daemon_socket, canary
            )
            eligible(state)
            if watch.alive(current):
                if current.get("handoff_protocol") != 1:
                    raise RuntimeError(
                        "Old waiter lacks delivery synchronization; stop and inspect it first"
                    )
                if current["status"] != "cancelled":
                    # The waiter writes its own state on exit, so it cannot
                    # preserve an intent written into the watch's state file.
                    watch.atomic(
                        journal,
                        {
                            "watch": watch.watch_instance(current),
                            "daemon_socket": daemon_socket,
                            "canary": canary,
                        },
                    )
                    os.kill(current["pid"], signal.SIGTERM)
                deadline = time.monotonic() + 8
                while watch.alive(current) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if watch.alive(current):
                    raise RuntimeError(
                        "Old waiter did not exit; no replacement started"
                    )
                state = recover_interrupted_migration(
                    json.loads(path.read_text()), journal, daemon_socket, canary
                )
            eligible(state)
            state.setdefault("delivery_migrations", []).append(
                {
                    "at": time.time(),
                    "from": state.get("delivery", "queue"),
                    "to": "daemon",
                    "deadline": state["deadline"],
                }
            )
            state.update(
                status="queued", delivery="daemon", daemon_socket=daemon_socket
            )
            if canary:
                state["canary"] = True
            watch.atomic(path, state)
            journal.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "If migration was interrupted, rerun the same command to keep the saved "
            "event cursor and original deadline. An explicit cancellation blocks recovery."
        ),
    )
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--canary", action="store_true")
    parser.add_argument(
        "--daemon-socket",
        default=str(
            Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
            / "app-server-control/app-server-control.sock"
        ),
    )
    args = parser.parse_args()
    path = args.state.resolve()
    prepare(path, args.daemon_socket, args.canary)
    os.execv(
        os.sys.executable,
        [
            os.sys.executable,
            str(Path(__file__).with_name("watch.py")),
            "resume",
            "--state",
            str(path),
        ],
    )


if __name__ == "__main__":
    main()
