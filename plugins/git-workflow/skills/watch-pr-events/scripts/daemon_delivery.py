"""Execute an authorized continuation on the host daemon, with a durable delivery receipt."""

import json
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

import owner_delivery
from host_rpc import RPC, RPCConnectionError, RPCError, RPCRequest
from state_io import atomic_json as receipt


class NeedsInput(RuntimeError):
    pass


class UnsentDelivery(RuntimeError):
    """A transient pre-dispatch failure with no continuation submitted."""


class RejectedDelivery(RuntimeError):
    """App Server definitively rejected admission of the continuation."""


class CancelledDelivery(SystemExit):
    """Cancellation was confirmed before submitting the continuation."""


class QueueStartUncertain(RuntimeError):
    """The exact queue/start request may have been admitted."""


def rollout_items(path):
    with Path(path).open() as file:
        for line in file:
            try:
                yield json.loads(line)
            except ValueError:
                continue  # A concurrent writer may have a partial last line.


def history(path):
    """Read lifecycle markers and the most recent execution context, without guessing idleness."""
    context = None
    active = None
    for item in rollout_items(path):
        payload = item.get("payload", {})
        if item.get("type") == "turn_context":
            context = payload
        if item.get("type") == "event_msg":
            if payload.get("type") in ("task_started", "turn_started"):
                active = payload.get("turn_id", "unknown")
            elif payload.get("type") in (
                "task_complete",
                "turn_complete",
                "turn_aborted",
            ):
                if active in (None, "unknown", payload.get("turn_id")):
                    active = None
    if context is None:
        raise RuntimeError("No saved execution context")
    return context, active


def resume_params(thread, context):
    """Recreate the saved restricted profile and approval routing, never full-access defaults."""
    profile = context.get("permission_profile", {})
    if (
        profile.get("type") != "managed"
        or profile.get("network") != "restricted"
        or profile.get("file_system", {}).get("type") != "restricted"
    ):
        raise RuntimeError(
            "Headless delivery requires a saved restricted managed permission profile"
        )
    filesystem = {}
    for rule in profile.get("file_system", {}).get("entries", []):
        path = rule["path"]
        if path["type"] == "special":
            special = path["value"]
            kind = special["kind"]
            subpath = special.get("subpath")
            if kind == "project_roots":
                if subpath is None:
                    subpath = "."
                if (
                    not isinstance(subpath, str)
                    or not subpath
                    or Path(subpath).is_absolute()
                    or ".." in Path(subpath).parts
                    or subpath == "~"
                    or subpath.startswith(("./", "~/"))
                    or any(char in subpath for char in "*?[]")
                ):
                    raise RuntimeError("Unsupported saved filesystem scope")
                scopes = filesystem.setdefault(":workspace_roots", {})
                access = rule["access"]
                if (
                    not isinstance(scopes, dict)
                    or scopes.setdefault(subpath, access) != access
                ):
                    raise RuntimeError("Conflicting saved filesystem scope")
                continue
            if subpath is not None:
                raise RuntimeError("Unsupported saved filesystem scope")
            target = ":" + kind
        elif path["type"] == "path":
            target = path.get("path")
            if not target or not Path(target).is_absolute():
                raise RuntimeError("Invalid saved filesystem path")
        else:
            raise RuntimeError("Unsupported saved filesystem rule")
        access = rule["access"]
        if filesystem.setdefault(target, access) != access:
            raise RuntimeError("Conflicting saved filesystem rule")
    if not filesystem or not context.get("model") or not context.get("effort"):
        raise RuntimeError("Incomplete saved execution context")
    name = "watch_" + thread.replace("-", "_")
    return {
        "threadId": thread,
        "excludeTurns": True,
        "model": context["model"],
        "cwd": context["cwd"],
        "approvalPolicy": context["approval_policy"],
        "approvalsReviewer": context["approvals_reviewer"],
        "permissions": name,
        "config": {
            "model_reasoning_effort": context["effort"],
            "permissions": {
                name: {"filesystem": filesystem, "network": {"enabled": False}}
            },
        },
    }


def read_before_dispatch(rpc, state):
    try:
        return owner_delivery.read_thread(rpc, state["thread"])
    except (TimeoutError, RPCConnectionError, EOFError) as error:
        raise UnsentDelivery("App Server thread read failed before delivery") from error


def start_queued_delivery(rpc, state, record, rollout, request):
    """Start the exact queue entry, retrying only an explicit busy rejection."""
    queued_id = record["queued_submission_id"]
    params = {"threadId": state["thread"], "queuedSubmissionId": queued_id}
    while time.time() < state["deadline"]:
        if record.get("queue_start_was_busy"):
            if owner_delivery.observe(rollout, record["marker"]):
                break
            time.sleep(min(2, max(0, state["deadline"] - time.time())))
            if time.time() >= state["deadline"]:
                break
            try:
                thread = owner_delivery.read_thread(rpc, state["thread"])
            except TimeoutError:
                if time.time() < state["deadline"]:
                    raise
                break
            rollout = thread["path"]
            if thread.get("status", {}).get("type") != "idle":
                continue
            if time.time() >= state["deadline"]:
                break
        try:
            record["queue_start_pending"] = True
            result = rpc.call("thread/queue/start", params, request=request)
            turn = result["turn"]["id"]
            if not isinstance(turn, str) or not turn:
                raise ValueError("App Server returned an invalid turn ID")
            return turn, rollout
        except RPCError as error:
            if error.code != -32600:
                if error.code == -32601:  # Method not found; the request did not run.
                    record.pop("queue_start_pending", None)
                    raise
                raise QueueStartUncertain() from error
            if error.message == "thread already has an active or pending turn":
                # The rejection excludes our explicit start, but an owner can consume the item.
                record["queue_start_was_busy"] = True
                record.pop("queue_start_pending", None)
                continue
            record.pop("queue_start_pending", None)
            if error.message == f"queued submission not found: {queued_id}":
                break
            raise
        except (
            OSError,
            EOFError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
        ) as error:
            raise QueueStartUncertain() from error
    return None, rollout


def deliver(state, message):
    """Wait for the owning turn, then observe actual start and completion; never retry an uncertain start."""
    path = Path(state["state_path"]).with_suffix(".delivery.json")
    record = {
        "thread": state["thread"],
        "event": state.get("event", {}),
        "detected_at": time.time(),
        "status": "waiting_for_idle",
        "delivery": "daemon",
    }
    receipt(path, record)
    rpc = None
    started = False
    turn = None
    cleanup_until = None
    try:
        if time.time() >= state["deadline"]:
            raise RuntimeError("Original watch deadline expired before delivery")
        try:
            rpc = RPC(
                state["daemon_socket"],
                deadline=datetime.fromtimestamp(state["deadline"], timezone.utc),
            )
        except (
            FileNotFoundError,
            ConnectionRefusedError,
            RPCConnectionError,
            TimeoutError,
            EOFError,
        ) as error:
            raise UnsentDelivery(
                "App Server connection failed before delivery"
            ) from error
        thread = read_before_dispatch(rpc, state)
        context, active = history(thread["path"])
        if active or thread.get("status", {}).get("type") == "active":
            started = True
            return owner_delivery.deliver(
                rpc, state, message, record, path, receipt, rollout=thread["path"]
            )
        params = resume_params(state["thread"], context)
        try:
            resumed = rpc.call("thread/resume", params)
        except EOFError as error:
            raise UnsentDelivery("App Server disconnected before queueing") from error
        except RPCError as error:
            if error.code != -32600 or "active writer" not in error.message:
                raise
            # The existing writer consumes the queue when its current turn ends.
            started = True
            return owner_delivery.deliver(
                rpc, state, message, record, path, receipt, rollout=thread["path"]
            )
        if (
            resumed["model"] != context["model"]
            or resumed["reasoningEffort"] != context["effort"]
            or resumed["cwd"] != context["cwd"]
            or resumed["approvalPolicy"] != context["approval_policy"]
            or resumed["approvalsReviewer"] != context["approvals_reviewer"]
            or resumed.get("activePermissionProfile", {}).get("id")
            != params["permissions"]
        ):
            raise RuntimeError(
                "Daemon did not preserve saved model/permissions/approval routing"
            )
        # Recheck the persisted lifecycle after loading to avoid stealing a desktop turn.
        if (
            history(thread["path"])[1]
            or resumed["thread"]["status"]["type"] == "active"
        ):
            raise UnsentDelivery("Owning thread became active during handoff")
        if time.time() >= state["deadline"]:
            raise RuntimeError("Original watch deadline expired before turn start")
        record.update(
            status="start_pending",
            model=resumed["model"],
            effort=resumed["reasoningEffort"],
            requested_at=time.time(),
        )
        receipt(path, record)
        if time.time() >= state["deadline"]:
            raise NeedsInput("Original watch deadline expired before turn start")
        thread = read_before_dispatch(rpc, state)
        if (
            thread.get("status", {}).get("type") == "active"
            or history(thread["path"])[1]
        ):
            raise UnsentDelivery("Owning thread became active during handoff")
        if time.time() >= state["deadline"]:
            raise NeedsInput("Original watch deadline expired before turn start")
        # Queue admission always starts an idle turn, even when an owner consumes
        # this submission before our explicit start can run.
        started = True
        owner_delivery.enqueue(
            rpc,
            state,
            message,
            record,
            path,
            receipt,
            route="daemon_queue",
            rollout=thread["path"],
        )
        start_request = RPCRequest()
        try:
            if time.time() >= state["deadline"]:
                raise NeedsInput("Original watch deadline expired before turn start")
            turn, rollout = start_queued_delivery(
                rpc, state, record, thread["path"], start_request
            )
        except (QueueStartUncertain, KeyboardInterrupt, SystemExit) as error:
            if record.pop("queue_start_pending", False):
                cleanup_until = owner_delivery.cleanup_deadline()
                owner_delivery.recover_queue_request(
                    rpc,
                    state,
                    record,
                    message,
                    thread["path"],
                    start_request,
                    cleanup_until,
                    starting=True,
                )
            if isinstance(error, QueueStartUncertain):
                raise error.__cause__ from None
            raise
        except Exception:
            owner_delivery.cleanup_after_error(rpc, state, record, path, receipt)
            raise
        record.pop("queue_start_pending", None)
        if turn is None:
            # Confirm marked owner completion or clean up the exact queue entry.
            return owner_delivery.finish_queued_delivery(
                rpc, state, record, path, receipt, rollout=rollout
            )
        record.update(status="accepted", turn_id=turn, accepted_at=time.time())
        receipt(path, record)
        canary_seen = False
        while True:
            event = rpc.pop_pending()
            if event is None:
                if time.time() >= state["deadline"]:
                    raise NeedsInput("Original deadline reached during continuation")
                try:
                    event = rpc.recv()
                except socket.timeout:
                    continue
            if "method" in event and "id" in event:
                raise NeedsInput(
                    "Headless turn requires interactive approval, input or unavailable client tools"
                )
            method = event.get("method")
            params = event.get("params", {})
            if params.get("threadId") != state["thread"]:
                continue
            if method == "item/completed" and params.get("turnId") == turn:
                item = params.get("item", {})
                if item.get(
                    "type"
                ) == "agentMessage" and "HOST_CONTINUATION_OK" in item.get("text", ""):
                    canary_seen = True
            observed_turn = params.get("turn", {})
            if observed_turn.get("id") != turn:
                continue
            if method == "turn/started":
                record.update(status="running", started_at=time.time())
                receipt(path, record)
            elif method == "turn/completed":
                # The matching turn is terminal and no longer needs an interrupt.
                turn = None
                observed_at = time.time()
                completed_at = observed_turn.get("completedAt")
                if type(completed_at) is int:
                    # App Server timestamps are rounded down to whole seconds.
                    # Late observation must establish the entire second was in time.
                    late = completed_at >= state["deadline"] or (
                        observed_at >= state["deadline"]
                        and completed_at + 1 > state["deadline"]
                    )
                else:
                    late = observed_at >= state["deadline"]
                if late:
                    raise NeedsInput(
                        "Original deadline reached before confirmed continuation completion"
                    )
                if observed_turn.get("status") != "completed":
                    raise NeedsInput("Headless continuation did not complete")
                if "started_at" not in record:
                    raise NeedsInput("Missing matching turn start; inspect the chat")
                if state.get("canary") and not canary_seen:
                    raise NeedsInput(
                        "Canary turn completed without the expected marker"
                    )
                record.update(
                    status="completed",
                    completed_at=(
                        completed_at if type(completed_at) is int else observed_at
                    ),
                    canary_verified=canary_seen,
                )
                receipt(path, record)
                if state.get("canary"):
                    receipt(path.with_suffix(".canary.json"), record)
                return f"Host daemon completed turn {record['turn_id']}"
    except (Exception, KeyboardInterrupt, SystemExit) as error:
        cancelled = isinstance(error, (KeyboardInterrupt, SystemExit))
        if (
            cancelled
            and rpc
            and record["status"] == "queued_for_owner"
            and not turn
            and "queue_start_recovery" not in record
            and "queue_add_recovery" not in record
            and "queued_submission_deleted" not in record
        ):
            try:
                owner_delivery.remove_queued_submission(rpc, state["thread"], record)
            except (
                RuntimeError,
                OSError,
                EOFError,
                ValueError,
                KeyError,
            ) as cleanup_error:
                record["queue_cleanup_error_type"] = type(cleanup_error).__name__
        # Either queue route can admit automatically. Deleting a row does not
        # establish that the continuation never started.
        if cancelled and not started:
            record.update(status="cancelled", cancelled_at=time.time())
            receipt(path, record)
            exit_code = error.code if isinstance(error, SystemExit) else 130
            raise CancelledDelivery(exit_code) from error
        recorded_error = (
            error.__cause__
            if isinstance(error, UnsentDelivery) and error.__cause__
            else error
        )
        queue_status = record["status"]
        delivery_possible = started and queue_status not in (
            "queue_unsent",
            "queue_rejected",
        )
        record.update(
            status=(
                "needs_input"
                if isinstance(error, NeedsInput)
                else (
                    "delivery_uncertain" if delivery_possible else "failed_before_start"
                )
            ),
            error_type=type(recorded_error).__name__,
            failed_at=time.time(),
        )
        receipt(path, record)
        if queue_status == "queue_unsent":
            raise UnsentDelivery(
                "App Server disconnected before sending queue add"
            ) from error
        if queue_status == "queue_rejected":
            raise RejectedDelivery("App Server rejected queue add") from error
        raise
    finally:
        if rpc:
            # Queue admission recovery already used the socket cleanup window.
            if "queue_add_recovery" not in record:
                if cleanup_until is None:
                    cleanup_until = owner_delivery.cleanup_deadline()
                rpc.set_deadline(cleanup_until)
                if turn and record.get("status") != "completed":
                    try:
                        with owner_delivery.cleanup_calls(rpc, cleanup_until) as call:
                            call(
                                "turn/interrupt",
                                {"threadId": state["thread"], "turnId": turn},
                            )
                    except (RuntimeError, OSError, EOFError, StopIteration):
                        pass
                try:
                    rpc.call("thread/unsubscribe", {"threadId": state["thread"]})
                except (RuntimeError, OSError, EOFError):
                    pass
            rpc.close()
