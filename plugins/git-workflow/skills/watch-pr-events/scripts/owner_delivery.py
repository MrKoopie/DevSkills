"""Deliver through the existing chat owner without taking or releasing its writer."""

import json
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from host_rpc import RPCError, RPCRequest, RPCUnsentConnectionError

RECOVERY_ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, RuntimeError)
INTERRUPT_RESERVE = timedelta(seconds=1)


class CleanupReconnectError(RuntimeError):
    """Replacement setup failed before the cleanup request could be sent."""


def observe(path, marker):
    """Bind the unique delivered user message to its surrounding turn lifecycle."""
    turn = None
    matched = None
    started = None
    with Path(path).open() as file:
        for line in file:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            p = item.get("payload", {})
            if item.get("type") == "event_msg" and p.get("type") in (
                "task_started",
                "turn_started",
            ):
                turn = p.get("turn_id")
                started = item.get("timestamp")
            if (
                item.get("type") == "response_item"
                and p.get("type") == "message"
                and p.get("role") == "user"
            ):
                if any(marker in c.get("text", "") for c in p.get("content", [])):
                    matched = turn
            if (
                matched
                and item.get("type") == "event_msg"
                and p.get("turn_id") == matched
            ):
                if p.get("type") == "turn_aborted":
                    raise RuntimeError("Owner continuation was aborted; do not requeue")
                if p.get("type") in ("task_complete", "turn_complete"):
                    return {
                        "turn_id": matched,
                        "started_at": started,
                        "completed_at": item.get("timestamp"),
                        "last_agent_message": p.get("last_agent_message", ""),
                    }
    return {"turn_id": matched, "started_at": started} if matched else None


def read_thread(rpc, thread_id, *, call=None):
    call = rpc.call if call is None else call
    thread = call("thread/read", {"threadId": thread_id, "includeTurns": False})[
        "thread"
    ]
    if thread["id"] != thread_id or not thread.get("path"):
        raise RuntimeError("Wrong delivery thread")
    return thread


def cleanup_deadline():
    return datetime.fromtimestamp(time.time() + 5, timezone.utc)


@contextmanager
def cleanup_calls(rpc, deadline):
    """Reconnect within the cleanup window without replaying possible writes."""
    fresh = None
    original_broken = False
    setup_failed = False

    def call_deadline(timeout, limit):
        now = time.time()
        if now >= limit.timestamp():
            raise TimeoutError("App Server cleanup deadline reached")
        if timeout is None:
            return limit
        return min(limit, datetime.fromtimestamp(now + timeout, timezone.utc))

    def call(method, params, *, timeout=None, until=None):
        nonlocal fresh, original_broken, setup_failed
        limit = min(deadline, until) if until is not None else deadline
        attempt_deadline = call_deadline(timeout, limit)
        if fresh is None and not original_broken:
            rpc.set_deadline(attempt_deadline)
            try:
                return rpc.call(method, params)
            except (ConnectionError, EOFError) as error:
                original_broken = True
                if method != "thread/read" and not isinstance(
                    error, RPCUnsentConnectionError
                ):
                    raise
        if fresh is None:
            try:
                # A failed short handshake may need more than a probe's time limit.
                fresh = rpc.reconnect(
                    deadline=limit if setup_failed else attempt_deadline
                )
            except RECOVERY_ERRORS as error:
                setup_failed = True
                raise CleanupReconnectError() from error
        fresh.set_deadline(call_deadline(timeout, limit))
        try:
            return fresh.call(method, params)
        except (ConnectionError, EOFError) as error:
            with suppress(OSError):
                fresh.close()
            fresh = None
            if method == "thread/read" or isinstance(error, RPCUnsentConnectionError):
                raise CleanupReconnectError() from error
            raise

    try:
        yield call
    finally:
        if fresh is not None:
            fresh.close()


def delete_queued_submission(call, thread_id, record):
    cleanup = call(
        "thread/queue/delete",
        {"threadId": thread_id, "queuedSubmissionId": record["queued_submission_id"]},
    )
    if not isinstance(cleanup, dict) or not isinstance(cleanup.get("deleted"), bool):
        raise RuntimeError(
            "Owner queue cleanup could not confirm owner queue submission deletion"
        )
    record["queued_submission_deleted"] = cleanup["deleted"]
    return cleanup["deleted"]


def retry_unsent_cleanup(operation, deadline):
    while True:
        try:
            return operation()
        except CleanupReconnectError as error:
            remaining = deadline.timestamp() - time.time()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
            if time.time() >= deadline.timestamp():
                raise error.__cause__ from None


def remove_queued_submission(rpc, thread_id, record):
    deadline = cleanup_deadline()
    with cleanup_calls(rpc, deadline) as call:
        return retry_unsent_cleanup(
            lambda: delete_queued_submission(call, thread_id, record), deadline
        )


def cleanup_after_error(rpc, state, record, path, write_receipt):
    """Try to remove the exact acknowledged submission without masking the failure."""
    try:
        remove_queued_submission(rpc, state["thread"], record)
    except Exception as cleanup_error:
        record["queue_cleanup_error_type"] = type(cleanup_error).__name__
    try:
        write_receipt(path, record)
    except OSError:
        pass


def submission_text(message, marker):
    return message + "\nDelivery reference: " + marker


def observe_queued_submission(path, thread_id, client_id, text, deadline):
    """Find the queue turn that received this exact submission in the verified rollout."""
    turn = None
    with Path(path).open() as file:
        for line in file:
            if time.time() >= deadline:
                return None
            try:
                item = json.loads(line)
            except ValueError:
                continue  # The writer may be publishing a partial last line.
            if item.get("type") != "event_msg":
                continue
            payload = item.get("payload", {})
            kind = payload.get("type")
            if kind in ("task_started", "turn_started"):
                attribution = payload.get("turn_attribution") or {}
                turn = (
                    payload.get("turn_id")
                    if attribution.get("turn_trigger") == "queue"
                    else None
                )
            elif kind in ("task_complete", "turn_complete", "turn_aborted"):
                if payload.get("turn_id") in (None, turn):
                    turn = None
            elif isinstance(turn, str) and turn:
                if kind == "user_message" and (
                    payload.get("client_id") == client_id
                    and payload.get("message") == text
                ):
                    return turn
                if kind == "item_completed" and (
                    payload.get("thread_id") == thread_id
                    and payload.get("turn_id") == turn
                ):
                    message = payload.get("item", {})
                    content = message.get("content", [])
                    if (
                        message.get("type") == "UserMessage"
                        and message.get("client_id") == client_id
                        and len(content) == 1
                        and content[0].get("type") == "text"
                        and content[0].get("text") == text
                    ):
                        return turn
    return None


def _response_id(response, field):
    if not isinstance(response, dict) or "error" in response:
        return None
    try:
        entry_id = response["result"][field]["id"]
    except (KeyError, TypeError):
        return None
    return entry_id if isinstance(entry_id, str) and entry_id else None


def recover_queue_request(
    rpc, state, record, message, rollout, request, deadline, *, starting
):
    """Reconcile the exact queue request within one cleanup deadline without replaying it."""
    thread_id = state["thread"]
    expected_text = submission_text(message, record["marker"])
    recovery = "queue_start_recovery" if starting else "queue_add_recovery"
    record[recovery] = "turn_unconfirmed"
    recovery_end = deadline.timestamp()
    probe_deadline = deadline - INTERRUPT_RESERVE if starting else deadline
    probe_end = probe_deadline.timestamp()

    with cleanup_calls(rpc, deadline) as call:
        delete_pending = True

        def delete_if_known(*, until=deadline):
            nonlocal delete_pending
            if not delete_pending or not record.get("queued_submission_id"):
                return
            try:
                delete_queued_submission(
                    lambda method, params: call(method, params, timeout=1, until=until),
                    thread_id,
                    record,
                )
            except CleanupReconnectError as error:
                record["queue_cleanup_error_type"] = type(error.__cause__).__name__
                return
            except RECOVERY_ERRORS as error:
                record["queue_cleanup_error_type"] = type(error).__name__
            else:
                record.pop("queue_cleanup_error_type", None)
            delete_pending = False

        if not starting:
            queued_id = _response_id(rpc.take_response(request), "queuedSubmission")
            if queued_id is not None:
                record["queued_submission_id"] = queued_id
        while time.time() < recovery_end:
            turn_id = (
                _response_id(rpc.take_response(request), "turn") if starting else None
            )
            if not turn_id and time.time() < probe_end:
                # A late reply can arrive during either RPC. Leave time to act on it.
                delete_if_known(until=probe_deadline)
                try:
                    rollout = read_thread(
                        rpc,
                        thread_id,
                        call=lambda method, params: call(
                            method, params, timeout=0.2, until=probe_deadline
                        ),
                    )["path"]
                except TimeoutError:
                    pass
                except RECOVERY_ERRORS as error:
                    record[recovery + "_error_type"] = type(error).__name__
                if starting:
                    turn_id = _response_id(rpc.take_response(request), "turn")

            if starting and not turn_id and time.time() >= probe_end:
                # Reserve the remaining time for the original reply and its interrupt.
                rpc.set_deadline(deadline)
                try:
                    turn_id = _response_id(rpc.wait_response(request), "turn")
                except TimeoutError:
                    pass
                except RECOVERY_ERRORS as error:
                    record[recovery + "_error_type"] = type(error).__name__
                if not turn_id:
                    return

            if turn_id:
                record.update(turn_id=turn_id, queue_start_recovery="turn_acknowledged")
                try:
                    retry_unsent_cleanup(
                        lambda: call(
                            "turn/interrupt",
                            {"threadId": thread_id, "turnId": turn_id},
                            timeout=1,
                        ),
                        deadline,
                    )
                    record[recovery] = "interrupt_acknowledged"
                except RECOVERY_ERRORS as error:
                    record[recovery + "_error_type"] = type(error).__name__
                delete_if_known()
                return
            if not starting and not record.get("queued_submission_id"):
                queued_id = _response_id(rpc.take_response(request), "queuedSubmission")
                if queued_id is not None:
                    record["queued_submission_id"] = queued_id
                    delete_if_known()

            if rollout and "observed_turn_id" not in record and time.time() < probe_end:
                try:
                    observed = observe_queued_submission(
                        rollout,
                        thread_id,
                        record["client_user_message_id"],
                        expected_text,
                        probe_end,
                    )
                    if observed:
                        record.update(observed_turn_id=observed)
                        record[recovery] = "submission_observed"
                except RECOVERY_ERRORS as error:
                    record[recovery + "_error_type"] = type(error).__name__
            time.sleep(min(0.2, max(0, probe_end - time.time())))


def enqueue(rpc, state, message, record, path, write_receipt, *, route, rollout=None):
    """Persist one queue intent and its acknowledged server-assigned ID."""
    if time.time() >= state["deadline"]:
        raise RuntimeError("Original watch deadline expired before owner queueing")
    marker = "WATCH_DELIVERY_" + uuid.uuid4().hex
    client_id = str(uuid.uuid4())
    record.update(
        status="queue_pending",
        route=route,
        client_user_message_id=client_id,
        marker=marker,
    )
    write_receipt(path, record)
    if time.time() >= state["deadline"]:
        raise RuntimeError("Original watch deadline expired before owner queueing")
    # Persist queue intent before the request; a lost reply must never cause a duplicate enqueue.
    request = RPCRequest()
    try:
        result = rpc.call(
            "thread/queue/add",
            {
                "threadId": state["thread"],
                "clientUserMessageId": client_id,
                "input": [{"type": "text", "text": submission_text(message, marker)}],
            },
            request=request,
        )
        record.update(
            status="queued_for_owner",
            queued_submission_id=result["queuedSubmission"]["id"],
            queued_at=time.time(),
        )
    except RPCUnsentConnectionError:
        record["status"] = "queue_unsent"
        raise
    except RPCError:
        record["status"] = "queue_rejected"
        raise
    except (*RECOVERY_ERRORS, KeyboardInterrupt, SystemExit) as error:
        if isinstance(error, Exception):
            record["status"] = "delivery_uncertain"
        try:
            recover_queue_request(
                rpc,
                state,
                record,
                message,
                rollout,
                request,
                cleanup_deadline(),
                starting=False,
            )
        except RECOVERY_ERRORS as recovery_error:
            record["queue_add_recovery_error_type"] = type(recovery_error).__name__
        try:
            write_receipt(path, record)
        except OSError:
            pass
        raise
    try:
        write_receipt(path, record)
    except Exception:
        cleanup_after_error(rpc, state, record, path, write_receipt)
        raise


def deliver(rpc, state, message, record, path, write_receipt, *, rollout=None):
    """Queue exactly once; acknowledgement is never treated as turn completion."""
    enqueue(
        rpc,
        state,
        message,
        record,
        path,
        write_receipt,
        route="owner_queue",
        rollout=rollout,
    )
    return finish_queued_delivery(
        rpc, state, record, path, write_receipt, rollout=rollout
    )


def finish_queued_delivery(rpc, state, record, path, write_receipt, *, rollout=None):
    try:
        completion = wait_for_completion(
            rpc, state, record, path, write_receipt, rollout=rollout
        )
    except Exception:
        cleanup_after_error(rpc, state, record, path, write_receipt)
        raise
    if completion:
        timestamp = completion["completed_at"]
        if not isinstance(timestamp, str):
            raise RuntimeError("Owner turn completed without a valid timestamp")
        completed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if completed_at.tzinfo is None:
            raise RuntimeError(
                "Owner turn completed without a timezone-aware timestamp"
            )
        if completed_at.timestamp() >= state["deadline"]:
            raise RuntimeError("Owner turn completed after the original deadline")
        canary = "HOST_CONTINUATION_OK" in (completion["last_agent_message"] or "")
        if state.get("canary") and not canary:
            raise RuntimeError("Owner canary completed without marker")
        record.update(
            status="completed", completed_at=timestamp, canary_verified=canary
        )
        write_receipt(path, record)
        if state.get("canary"):
            write_receipt(path.with_suffix(".canary.json"), record)
        return "Existing chat owner completed turn " + completion["turn_id"]
    deleted = remove_queued_submission(rpc, state["thread"], record)
    write_receipt(path, record)
    if deleted:
        raise RuntimeError(
            "Original deadline expired; removed the pending owner queue submission"
        )
    raise RuntimeError(
        "Original deadline expired; owner queue submission was already absent; inspect the chat before retrying"
    )


def wait_for_completion(rpc, state, record, path, write_receipt, *, rollout):
    while True:
        if time.time() < state["deadline"]:
            try:
                rollout = read_thread(rpc, state["thread"])["path"]
            except TimeoutError:
                if rollout is None or time.time() < state["deadline"]:
                    raise
        if rollout is None:
            return None
        # At expiry, check only the last path verified by thread/read.
        expired = time.time() >= state["deadline"]
        evidence = observe(rollout, record["marker"])
        if evidence:
            if record.get("turn_id") != evidence["turn_id"]:
                record.update(
                    status="running",
                    turn_id=evidence["turn_id"],
                    started_at=evidence["started_at"],
                )
                write_receipt(path, record)
            if "completed_at" in evidence:
                return evidence
        if expired:
            return None
        time.sleep(min(2, max(0, state["deadline"] - time.time())))
