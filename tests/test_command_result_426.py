"""#426 / ADR-0023, plugin half: every lock command that carries a ``commandId`` is answered, and is
run only with the bridge node's permission.

Phrased adversarially, as the ADR's Confirmation section asks: not "does it dispatch?" but "when
could this run a lock command it should not have, or leave the controller waiting?". Where a test
must prove that something did NOT happen, the dispatch is made fatal (``indigo.device.lock``
raises if touched), so a path that wrongly reaches it fails loudly instead of passing quietly.

References to ``§N`` are ``docs/BRIDGE_PROTOCOL.md``.
"""
from __future__ import annotations

import asyncio
import inspect
import threading
import time
import warnings
from concurrent.futures import Future

import pytest

import bridge_protocol
from async_runtime import AsyncRuntime
from bridge_protocol import BridgeCommand
from export_store import ExportEntry

from fakes import InlineExecutor, RecordingRuntime, RelayDevice
from test_export_bridge import (  # noqa: F401  (fixtures used by name)
    Harness, bridge_mod, devices, errors_of, unbridgeable_role, warnings_of)

LOCK_ID = 900007
COMMAND_ID = "3f9a1c2b7d4e5a60-1"


def _handler():
    """The doorLock handler of the module the ``bridge_mod`` fixture has just reloaded."""
    import export_handlers  # pylint: disable=import-outside-toplevel
    return export_handlers.handler_for("doorLock")


def _lock(command_id=COMMAND_ID, connection_id=1, command="lock", args=None):
    return BridgeCommand(indigo_device_id=LOCK_ID, command=command, args=args or {},
                         command_id=command_id, connection_id=connection_id)


def _harness(bridge_mod, mock_logger, devices, role="doorLock"):
    devices.add(RelayDevice(LOCK_ID, "Front Door", onState=False,
                            ownerProps={"IsLockSubType": True}))
    h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(LOCK_ID, role)])
    h.start()
    return h


def _results(h):
    """Every ``command_result`` the client was asked to send, as ``(ok, reason)``."""
    return [(call[2], call[3]) for call in h.client.calls if call[0] == "command_result"]


def _begins(h):
    return [call for call in h.client.calls if call[0] == "command_begin"]


def _fatal_lock(mock_indigo_base):
    """Dispatching to Indigo is fatal: reaching it fails the test, not just an assertion."""
    boom = AssertionError("a lock command was dispatched to Indigo")
    mock_indigo_base.device.lock.side_effect = boom
    mock_indigo_base.device.unlock.side_effect = boom
    mock_indigo_base.device.turnOn.side_effect = boom
    mock_indigo_base.device.turnOff.side_effect = boom


def _nothing_dispatched(mock_indigo_base):
    """Belt and braces: the fatal dispatcher's AssertionError would be caught as a failed dispatch,
    so also assert directly that Indigo was never called."""
    for name in ("lock", "unlock", "turnOn", "turnOff"):
        getattr(mock_indigo_base.device, name).assert_not_called()


class StallRuntime(RecordingRuntime):
    """A runtime for which one coroutine (``command_begin``) either never answers or cannot be
    scheduled at all, and everything else runs as in :class:`RecordingRuntime`."""

    def __init__(self, mode):
        super().__init__()
        self.mode = mode                 # "stall" | "raise"
        self.stalled: list[Future] = []

    def submit(self, coro):
        if getattr(coro.cr_code, "co_name", "") != "command_begin":
            return super().submit(coro)
        coro.close()
        if self.mode == "raise":
            raise RuntimeError("asyncio runtime is not running")
        future: Future = Future()
        self.stalled.append(future)
        return future


@pytest.fixture
def quick_wait(bridge_mod, monkeypatch):
    """The 5 s permission wait, made a few milliseconds so no test sleeps for real."""
    monkeypatch.setattr(bridge_mod, "COMMAND_BEGIN_WAIT", 0.05)


# ---------------------------------------------------------------------------
# Every exit path answers
# ---------------------------------------------------------------------------
class TestEveryPathIsAnswered:
    def test_success_is_ok_true_and_permission_was_asked_first(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        mock_indigo_base.device.lock.side_effect = lambda dev: h.client.calls.append(("lock",))
        h.bridge.on_command(_lock())
        assert [c[0] for c in h.client.calls if c[0] in ("command_begin", "lock", "command_result")] \
            == ["command_begin", "lock", "command_result"]
        assert _results(h) == [(True, None)]
        assert h.client.only("command_result")[1] == COMMAND_ID

    def test_a_device_that_is_not_exported(self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        h.start()
        _fatal_lock(mock_indigo_base)
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NOT_EXPORTED)]
        assert _begins(h) == []

    def test_a_role_this_build_cannot_bridge(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, unbridgeable_role):
        h = _harness(bridge_mod, mock_logger, devices, role=unbridgeable_role)
        _fatal_lock(mock_indigo_base)
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_ROLE_NOT_BRIDGED)]
        assert _begins(h) == []

    def test_a_bridge_that_is_stopping(self, bridge_mod, mock_logger, devices, mock_indigo_base):
        """A coroutine already queued on the loop when `stop()` ran: no worker, but an answer."""
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        entry = h.store.get(LOCK_ID)
        client = h.client
        h.bridge._stopped = True
        h.runtime.submit(h.bridge._dispatch_off_loop(
            _lock(), entry, _handler(), client))
        assert _results(h) == [(False, bridge_mod.REASON_BRIDGE_STOPPING)]

    def test_a_device_gone_from_indigo(self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(LOCK_ID, "doorLock")])
        h.start()                                       # no such Indigo device
        _fatal_lock(mock_indigo_base)
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_DEVICE_GONE)]
        assert _begins(h) == []

    def test_a_lookup_that_raises_keyerror_means_the_device_is_gone(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)

        def gone(_device_id):
            raise KeyError(LOCK_ID)

        h.bridge._device_lookup = gone
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_DEVICE_GONE)]

    def test_a_lookup_that_raises_anything_else_is_a_failed_lookup_not_a_deletion(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        """The repo's lookup rule: only KeyError says "gone". A transient IPC failure must not read
        as a deleted device, in the log or in the reason the node reports."""
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)

        def broken(_device_id):
            raise ConnectionError("IndigoServer did not answer")

        h.bridge._device_lookup = broken
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_LOOKUP_FAILED)]
        assert bridge_mod.REASON_LOOKUP_FAILED != bridge_mod.REASON_DEVICE_GONE
        said = warnings_of(mock_logger)
        assert "NOT the device having been deleted" in said and "no longer exists" not in said
        assert _begins(h) == []

    def test_a_dispatch_that_raises(self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        mock_indigo_base.device.lock.side_effect = RuntimeError("server said no")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_DISPATCH_FAILED)]

    def test_a_dispatch_that_raises_logs_the_controller_is_told_when_there_is_an_id(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        mock_indigo_base.device.lock.side_effect = RuntimeError("server said no")
        h.bridge.on_command(_lock())
        said = errors_of(mock_logger)
        assert "is being told the command failed" in said
        assert "pushing the real one back" not in said

    def test_a_dispatch_that_raises_keeps_the_old_wording_without_an_id(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        mock_indigo_base.device.lock.side_effect = RuntimeError("server said no")
        h.bridge.on_command(_lock(command_id=None))
        said = errors_of(mock_logger)
        assert "pushing the real one back" in said
        assert "is being told the command failed" not in said

    def test_a_command_the_role_does_not_define(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.bridge.on_command(_lock(command="setLevel", args={"level": 5}))
        assert _results(h) == [(False, bridge_mod.REASON_NOT_DEFINED)]

    def test_a_no_op(self, bridge_mod, mock_logger, devices, mock_indigo_base, monkeypatch):
        h = _harness(bridge_mod, mock_logger, devices)
        monkeypatch.setattr(_handler(), "dispatch",
                            lambda *_a: "the lock reports it is already locked")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NO_CHANGE)]

    def test_an_exception_after_dispatch_returned_does_not_change_ok_true(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, monkeypatch):
        """The Indigo call already happened; a failure pushing state afterwards must not make the
        controller be told a lock that DID move had failed."""
        h = _harness(bridge_mod, mock_logger, devices)
        handler = _handler()
        monkeypatch.setattr(handler, "commanded_states", lambda *_a: {"locked": True})

        def boom(*_a):
            raise RuntimeError("push failed")

        monkeypatch.setattr(h.bridge, "_push_commanded", boom)
        h.bridge.on_command(_lock())
        mock_indigo_base.device.lock.assert_called_once()
        assert _results(h) == [(True, None)]

    def test_an_exception_before_dispatch_returns_is_ok_false(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, monkeypatch):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)

        def boom(*_a):
            raise RuntimeError("permission machinery exploded")

        monkeypatch.setattr(h.bridge, "_ask_permission", boom)
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_COMMAND_FAILED)]

    def test_a_failure_to_send_the_result_is_not_raised(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.client.fail["command_result"] = ConnectionError("socket gone")
        h.bridge.on_command(_lock())                     # must not raise
        mock_indigo_base.device.lock.assert_called_once()

    def test_reasons_are_distinct(self, bridge_mod):
        reasons = [getattr(bridge_mod, name) for name in dir(bridge_mod) if name.startswith("REASON_")]
        assert len(reasons) == len(set(reasons)) >= 12


# ---------------------------------------------------------------------------
# No commandId: exactly as before
# ---------------------------------------------------------------------------
class TestWithoutACommandId:
    def test_a_lock_command_without_an_id_is_dispatched_with_no_begin_and_no_result(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.bridge.on_command(bridge_protocol.parse_command(
            {"indigoDeviceId": LOCK_ID, "command": "lock", "args": {}}))
        mock_indigo_base.device.lock.assert_called_once()
        assert "command_begin" not in h.client.names()
        assert "command_result" not in h.client.names()

    def test_no_result_is_sent_for_an_unrun_command_without_an_id(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(LOCK_ID, "doorLock")])
        h.start()                                        # device absent
        h.bridge.on_command(_lock(command_id=None))
        mock_indigo_base.device.lock.assert_not_called()
        assert "command_result" not in h.client.names()

    def test_a_wedged_command_without_an_id_keeps_todays_message(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, monkeypatch):
        monkeypatch.setattr(bridge_mod, "COMMAND_TIMEOUT", 0.01)
        h = _harness(bridge_mod, mock_logger, devices)
        h.executor.hang = True
        h.bridge.on_command(_lock(command_id=None))
        errors = " ".join(str(c.args[0]) for c in mock_logger.error.call_args_list)
        assert "already shows it as done" in errors


# ---------------------------------------------------------------------------
# Permission: with a dispatcher that RAISES if called
# ---------------------------------------------------------------------------
class TestPermission:
    def test_permission_refused_is_not_dispatched(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = False
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_REFUSED)]
        _nothing_dispatched(mock_indigo_base)
        said = warnings_of(mock_logger)
        assert "Front Door" in said and "NOT run" in said and "Nothing was sent" in said

    def test_an_error_response_is_a_refusal(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = bridge_protocol.BridgeProtocolError(
            bridge_protocol.ERR_NOT_ATTACHED, "superseded")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_REFUSED)]
        _nothing_dispatched(mock_indigo_base)

    @pytest.mark.parametrize("answer", ["yes", 1, None, {"accepted": True}])
    def test_only_exactly_true_permits(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, answer):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = answer
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_REFUSED)]
        _nothing_dispatched(mock_indigo_base)

    def test_no_answer_in_time_is_not_dispatched(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, quick_wait):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.bridge._runtime = h.runtime = StallRuntime("stall")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        _nothing_dispatched(mock_indigo_base)
        assert h.runtime.stalled and h.runtime.stalled[0].cancelled(), \
            "the abandoned request must be cancelled so a late answer finds nobody"
        assert "did not reply within 5 seconds" in warnings_of(mock_logger)

    def test_a_request_that_could_not_be_sent_is_no_answer(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = ConnectionError("socket died")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        _nothing_dispatched(mock_indigo_base)

    def test_a_stopped_or_closed_loop_is_a_refusal_not_an_escaping_exception(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.bridge._runtime = h.runtime = StallRuntime("raise")
        h.bridge.on_command(_lock())                     # must not raise
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        _nothing_dispatched(mock_indigo_base)

    def test_a_command_from_an_earlier_connection_asks_nothing_and_runs_nothing(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.connection_id = 2                       # the socket was replaced after it arrived
        h.bridge.on_command(_lock(connection_id=1))
        assert _begins(h) == [], "no command_begin may be sent for a command from another connection"
        assert _results(h) == [(False, bridge_mod.REASON_CONNECTION_CHANGED)]
        _nothing_dispatched(mock_indigo_base)
        assert "dropped or was restarted" in warnings_of(mock_logger)

    def test_an_unstamped_command_can_only_be_refused(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.bridge.on_command(_lock(connection_id=0))
        assert _begins(h) == []
        assert _results(h) == [(False, bridge_mod.REASON_CONNECTION_CHANGED)]
        _nothing_dispatched(mock_indigo_base)

    def test_each_refusal_carries_its_own_reason(self, bridge_mod):
        reasons = {bridge_mod.REASON_REFUSED, bridge_mod.REASON_NO_PERMISSION_ANSWER,
                   bridge_mod.REASON_CONNECTION_CHANGED}
        assert reasons == {"refused", "no permission answer", "connection changed"}
        # Plus the internal key for "the question could not even be put" (sent as no permission answer).
        assert set(bridge_mod._PERMISSION_REFUSAL_TEXT) == reasons | {bridge_mod._REFUSAL_COULD_NOT_ASK}
        for text in bridge_mod._PERMISSION_REFUSAL_TEXT.values():
            assert "controller (e.g. Apple Home)" in text and "Home app" not in text

    def test_a_command_with_no_client_to_ask_is_refused_not_crashed(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        entry = h.store.get(LOCK_ID)
        outcome = h.bridge._apply_command(_lock(), entry, _handler(), None)
        assert outcome == (False, bridge_mod.REASON_BRIDGE_STOPPING)
        _nothing_dispatched(mock_indigo_base)

    def test_the_wait_is_not_shorter_than_the_nodes_window(self, bridge_mod):
        assert bridge_mod.COMMAND_BEGIN_WAIT == 5.0

    def test_the_permission_is_asked_after_the_device_lookup(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        real = h.bridge._device_lookup

        def recording(device_id):
            h.client.calls.append(("lookup", device_id))
            return real(device_id)

        h.bridge._device_lookup = recording
        h.bridge.on_command(_lock())
        names = [c[0] for c in h.client.calls if c[0] in ("lookup", "command_begin")]
        assert names == ["lookup", "command_begin"]

    def test_a_failed_lookup_is_fatal_to_the_begin(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        """Pins the same order from the other side: if the lookup fails, nothing is asked."""
        h = _harness(bridge_mod, mock_logger, devices)
        h.client.begin_answer = AssertionError("command_begin was sent before/without a lookup")

        def broken(_device_id):
            raise RuntimeError("lookup failed")

        h.bridge._device_lookup = broken
        h.bridge.on_command(_lock())
        assert _begins(h) == []


# ---------------------------------------------------------------------------
# Real loop, real worker: late answers, late returns, and no deadlock
# ---------------------------------------------------------------------------
class TestRealThreads:
    @pytest.fixture
    def real(self, bridge_mod, mock_logger, devices):
        runtime = AsyncRuntime(mock_logger)
        runtime.start()
        h = _harness(bridge_mod, mock_logger, devices)
        h.bridge._runtime = runtime
        h.bridge._executor_factory = bridge_mod._command_executor
        h.bridge._executor = None
        yield runtime, h
        runtime.stop()
        if h.bridge._executor is not None:
            h.bridge._executor.shutdown(wait=True)

    def test_work_cancelled_by_shutdown_is_answered(
            self, bridge_mod, real, mock_indigo_base):
        """`stop()` shuts the executor down with `cancel_futures`: the queued command never ran."""
        runtime, h = real
        _fatal_lock(mock_indigo_base)
        answered = threading.Event()

        class Cancelling(InlineExecutor):
            def submit(self, fn, *args, **kwargs):
                self.submitted += 1
                future: Future = Future()
                future.cancel()
                return future

        async def record_result(command_id, ok, reason=None, timeout=None):
            h.client.calls.append(("command_result", command_id, ok, reason))
            answered.set()
            return True

        h.client.command_result = record_result
        h.bridge._executor = Cancelling()
        runtime.call_soon(h.bridge.on_command, _lock())
        assert answered.wait(5)
        assert _results(h) == [(False, bridge_mod.REASON_BRIDGE_STOPPING)]

    def test_a_late_accepted_after_the_wait_ended_does_not_dispatch(
            self, bridge_mod, real, mock_indigo_base, quick_wait):
        runtime, h = real
        _fatal_lock(mock_indigo_base)
        done = threading.Event()

        async def slow_begin(command_id, connection_id, timeout=None):
            h.client.calls.append(("command_begin", command_id))
            await asyncio.sleep(0.4)                     # far past the 0.05 s wait
            return True

        async def record_result(command_id, ok, reason=None, timeout=None):
            h.client.calls.append(("command_result", command_id, ok, reason))
            done.set()
            return True

        h.client.command_begin = slow_begin
        h.client.command_result = record_result
        runtime.call_soon(h.bridge.on_command, _lock())
        assert done.wait(5), "no command_result arrived"
        time.sleep(0.5)                                  # let the late `accepted: true` land
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        mock_indigo_base.device.lock.assert_not_called()

    def test_a_dispatch_that_returns_after_command_timeout_still_answers(
            self, bridge_mod, real, mock_logger, mock_indigo_base, monkeypatch):
        runtime, h = real
        monkeypatch.setattr(bridge_mod, "COMMAND_TIMEOUT", 0.05)
        release, started, answered = threading.Event(), threading.Event(), threading.Event()

        def slow_lock(_dev):
            started.set()
            assert release.wait(5)

        mock_indigo_base.device.lock.side_effect = slow_lock

        async def record_result(command_id, ok, reason=None, timeout=None):
            h.client.calls.append(("command_result", command_id, ok, reason))
            answered.set()
            return True

        h.client.command_result = record_result
        try:
            runtime.call_soon(h.bridge.on_command, _lock())
            assert started.wait(5)
            deadline = time.monotonic() + 5              # poll: no fixed sleep decides this
            while time.monotonic() < deadline and not any(
                    "has not returned" in str(c.args[0]) for c in mock_logger.error.call_args_list):
                time.sleep(0.01)
            said = " ".join(str(c.args[0]) for c in mock_logger.error.call_args_list)
            assert "has not returned" in said
            # The wording must not claim what the plugin cannot know (the call may be mid-flight).
            assert "will not run late" not in said and "not responding" not in said
            assert "may still complete late" in said and "check the lock's actual state" in said
            assert "already told the controller this command failed" in said
            assert not answered.is_set(), "nothing may be reported before the call has returned"
            release.set()
            assert answered.wait(5), "a call that returns late must still be answered"
            assert _results(h) == [(True, None)]
        finally:
            release.set()

    def test_the_worker_blocking_on_the_loop_does_not_deadlock(
            self, real, mock_indigo_base):
        """The worker waits on the loop for the begin; the loop never waits on the worker. Several
        commands back to back through the real single worker and the real loop."""
        runtime, h = real
        results = []
        done = threading.Event()

        async def begin(command_id, connection_id, timeout=None):
            await asyncio.sleep(0.01)                    # a real round trip through the loop
            return True

        async def record_result(command_id, ok, reason=None, timeout=None):
            results.append((command_id, ok, reason))
            if len(results) == 5:
                done.set()
            return True

        h.client.command_begin = begin
        h.client.command_result = record_result
        for n in range(5):
            runtime.call_soon(h.bridge.on_command, _lock(command_id=f"id-{n}"))
        assert done.wait(10), f"deadlocked or lost: {results}"
        assert sorted(r[0] for r in results) == [f"id-{n}" for n in range(5)]
        assert all(ok for _id, ok, _reason in results)
        assert mock_indigo_base.device.lock.call_count == 5

    def test_a_loop_stopped_while_the_worker_waits_is_a_refusal(
            self, bridge_mod, real, mock_indigo_base, monkeypatch):
        """The bridge stopping under a worker that is waiting for permission: the worker returns
        promptly (it is not left hanging on a loop that will never answer) and runs nothing."""
        runtime, h = real
        monkeypatch.setattr(bridge_mod, "COMMAND_BEGIN_WAIT", 30.0)
        _fatal_lock(mock_indigo_base)
        waiting = threading.Event()
        sent = []

        async def never(command_id, connection_id, timeout=None):
            waiting.set()
            await asyncio.sleep(60)

        class Unsendable:
            """Not a coroutine: the loop is going down, so the result cannot be scheduled."""
            def close(self):
                pass

        def record(command_id, ok, reason=None, timeout=None):
            sent.append((ok, reason))
            return Unsendable()

        h.client.command_begin = never
        h.client.command_result = record
        # Not a coroutine either, so the (stopped) loop is never handed anything left pending.
        h.bridge._report_result = lambda *_a: Unsendable()
        runtime.call_soon(h.bridge.on_command, _lock())
        assert waiting.wait(5)
        started = time.monotonic()
        runtime.stop()                                   # cancels the pending begin
        # `shutdown(wait=True)` has no timeout, so run it on a thread we can bound.
        joiner = threading.Thread(target=h.bridge._executor.shutdown, kwargs={"wait": True})
        joiner.start()
        joiner.join(5)
        assert not joiner.is_alive(), "the worker hung on a loop that was stopped"
        assert time.monotonic() - started < 2
        mock_indigo_base.device.lock.assert_not_called()
        # The answer is handed to the loop from the worker future's done-callback. Whether that
        # callback still runs depends on how far the loop's shutdown had got (it raced on CI,
        # Python 3.13), so only its content is pinned: if anything was sent, it was this refusal.
        # When nothing is sent, the node's own wait ends the command.
        assert sent in ([], [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)])


# ---------------------------------------------------------------------------
# Review round: the log lines and the exits that were thin
# ---------------------------------------------------------------------------
class RaisingRuntime(RecordingRuntime):
    """``submit`` raises for ``command_begin`` WITHOUT closing the coroutine, as a stopped loop would;
    the code under test must close it itself."""

    def __init__(self):
        super().__init__()
        self.refused: list = []

    def submit(self, coro):
        if getattr(coro.cr_code, "co_name", "") != "command_begin":
            return super().submit(coro)
        self.refused.append(coro)
        raise RuntimeError("asyncio runtime is not running")


class TestResultReportingIsLoud:
    """A1: an ok:true the node did not take means the lock moved and the controller may say failed."""

    @pytest.mark.parametrize("failure", ["not_accepted", "send_failed"])
    def test_an_unreported_success_is_a_warning_naming_the_device(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, failure):
        h = _harness(bridge_mod, mock_logger, devices)
        if failure == "not_accepted":
            h.client.result_accepted = False
        else:
            h.client.fail["command_result"] = ConnectionError("socket gone")
        h.bridge.on_command(_lock())
        mock_indigo_base.device.lock.assert_called_once()
        said = warnings_of(mock_logger)
        assert 'for "Front Door" WAS carried out in Indigo' in said
        assert "controller (e.g. Apple Home)" in said and "next state update" in said

    def test_an_accepted_success_says_nothing(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.bridge.on_command(_lock())
        assert "WAS carried out" not in warnings_of(mock_logger)

    def test_an_unwanted_failure_stays_quiet(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.client.result_accepted = False
        mock_indigo_base.device.lock.side_effect = RuntimeError("server said no")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_DISPATCH_FAILED)]
        assert "WAS carried out" not in warnings_of(mock_logger)

    def test_a_result_that_could_not_even_be_scheduled_is_a_warning_for_ok_true(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        h.bridge._command_labels[LOCK_ID] = "Front Door"
        h.runtime.is_running = False                     # the loop is gone: nothing can be sent
        h.bridge._answer_command(h.client, _lock(), True, None)
        assert 'for "Front Door" WAS carried out' in warnings_of(mock_logger)
        mock_logger.warning.reset_mock()
        h.bridge._answer_command(h.client, _lock(), False, "x")
        assert "WAS carried out" not in warnings_of(mock_logger)


class TestPermissionFailureModes:
    def test_a_submit_that_raises_closes_the_coroutine_and_says_so_accurately(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.bridge._runtime = h.runtime = RaisingRuntime()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            h.bridge.on_command(_lock())
            import gc  # pylint: disable=import-outside-toplevel
            gc.collect()
        assert [str(w.message) for w in caught if "never awaited" in str(w.message)] == []
        assert h.runtime.refused
        assert inspect.getcoroutinestate(h.runtime.refused[0]) == inspect.CORO_CLOSED
        # The node is told the wire reason; the Indigo log says what really happened.
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        said = warnings_of(mock_logger)
        assert "could not ask the bridge node" in said and "did not reply" not in said
        _nothing_dispatched(mock_indigo_base)

    def test_a_programming_error_in_command_begin_is_a_warning_with_traceback_and_refuses(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = AttributeError("a bug")
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        _nothing_dispatched(mock_indigo_base)
        unexpected = [c for c in mock_logger.warning.call_args_list
                      if "failed unexpectedly" in str(c.args[0])]
        assert len(unexpected) == 1 and unexpected[0].kwargs.get("exc_info") is True

    @pytest.mark.parametrize("error", [TimeoutError(), ConnectionError("gone"), OSError("send")])
    def test_expected_outages_are_a_refusal_without_a_programming_error_warning(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, error):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.begin_answer = error
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_NO_PERMISSION_ANSWER)]
        assert "failed unexpectedly" not in warnings_of(mock_logger)


class TestConnectionIdentity:
    def test_a_command_stamped_by_a_replaced_client_is_refused_and_asks_nothing(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        """A6, with real client objects: ids are unique across objects, so the old client's stamp
        can never equal the new client's id."""
        import bridge_client  # pylint: disable=import-outside-toplevel
        old = object.__new__(bridge_client.BridgeClient)
        new = object.__new__(bridge_client.BridgeClient)
        old.connection_id = next(bridge_client._CONNECTION_IDS)     # as `_handshake` does
        new.connection_id = next(bridge_client._CONNECTION_IDS)
        assert old.connection_id != new.connection_id and old.connection_id >= 1
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)
        h.client.connection_id = new.connection_id                   # the live (replacement) client
        h.bridge.on_command(_lock(connection_id=old.connection_id))
        assert _begins(h) == []
        assert _results(h) == [(False, bridge_mod.REASON_CONNECTION_CHANGED)]
        _nothing_dispatched(mock_indigo_base)


class TestLogLines:
    def test_a_failed_lookup_names_the_underlying_cause(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)

        def broken(_device_id):
            try:
                raise ConnectionError("IndigoServer did not answer")
            except ConnectionError as inner:
                raise bridge_mod.DeviceLookupFailed(str(inner)) from inner

        h.bridge._device_lookup = broken
        h.bridge.on_command(_lock())
        said = warnings_of(mock_logger)
        assert "ConnectionError" in said and "DeviceLookupFailed" not in said

    def test_a_failure_after_a_successful_dispatch_says_the_command_reached_indigo(
            self, bridge_mod, mock_logger, devices, mock_indigo_base, monkeypatch):
        h = _harness(bridge_mod, mock_logger, devices)
        monkeypatch.setattr(_handler(), "commanded_states", lambda *_a: {"locked": True})

        def boom(*_a):
            raise RuntimeError("push failed")

        monkeypatch.setattr(h.bridge, "_push_commanded", boom)
        h.bridge.on_command(_lock())
        said = warnings_of(mock_logger)
        assert "reached Indigo device" in said and "updating the accessory's state afterwards" in said
        assert "dispatch failed" not in said and "push failed" in said

    def test_the_catch_alls_that_only_a_bug_reaches_warn_with_a_traceback(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        h = _harness(bridge_mod, mock_logger, devices)

        class Odd:                                        # `future.cancelled()` itself blows up
            def cancelled(self):
                raise RuntimeError("bug")

        h.bridge._answer_when_done(Odd(), _lock(), h.client)
        calls = [c for c in mock_logger.warning.call_args_list if "could not answer" in str(c.args[0])]
        assert len(calls) == 1 and calls[0].kwargs.get("exc_info") is True

        mock_logger.warning.reset_mock()
        h.client.command_result = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("bug"))
        h.bridge._answer_command(h.client, _lock(), False, "x")
        calls = [c for c in mock_logger.warning.call_args_list if "could not build" in str(c.args[0])]
        assert len(calls) == 1 and calls[0].kwargs.get("exc_info") is True


class TestDispatchOffLoop:
    def test_an_executor_that_refuses_after_shutdown_still_answers_bridge_stopping(
            self, bridge_mod, mock_logger, devices, mock_indigo_base):
        """D7: `run_in_executor` raising RuntimeError (shutdown raced `_command_worker`)."""
        h = _harness(bridge_mod, mock_logger, devices)
        _fatal_lock(mock_indigo_base)

        class Shutdown(InlineExecutor):
            def submit(self, fn, *args, **kwargs):
                raise RuntimeError("cannot schedule new futures after shutdown")

        h.bridge._executor = Shutdown()
        h.bridge.on_command(_lock())
        assert _results(h) == [(False, bridge_mod.REASON_BRIDGE_STOPPING)]
        assert h.bridge._submitted == 0, "a submit that failed must not count as queued"
        _nothing_dispatched(mock_indigo_base)
