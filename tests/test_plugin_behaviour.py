"""Behavioural tests for plugin.py glue (previously only hasattr-checked).

Plugin is built via __new__ to bypass indigo.PluginBase.__init__, then its
collaborators are replaced with fakes. Covers the action-command timeout/error
bridge, the status body, request parsing, the IWS reply envelope, and the
decommission error mapping (404 vs 503 vs 500).
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from concurrent.futures import TimeoutError as FuturesTimeoutError
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from conftest import _IndigoDict
import pytest

from launch_agent import STARTUP_GRACE_SECONDS, VERDICT_CONFLICT_FREE, VERDICT_DEAD, VERDICT_PENDING


@pytest.fixture
def plugin_mod(mock_indigo_base):
    import plugin as plugin_module
    importlib.reload(plugin_module)
    return plugin_module


@pytest.fixture
def plug(plugin_mod):
    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._start_ts = 0.0
    p.runtime = None
    p.matter = None
    p.device_sync = Mock()
    p.http = Mock()
    p.jobs = None
    p.pluginPrefs = _IndigoDict({})
    p.export_bridge = None
    p.bridge_process = None
    p._exported_ids = frozenset()
    p._subscribed_to_devices = False
    # Mirrors Plugin.__init__ (this fixture bypasses it via __new__): the periodic
    # port-conflict check's interval gate and last-logged verdict (#182), and the
    # bridge agent's own pair of the same (#187).
    p._next_port_check = 0.0
    p._last_port_conflict = None
    p._next_bridge_port_check = 0.0
    p._last_bridge_port_conflict = None
    # Mirrors Plugin.__init__: the (running, pinned) pairs the version-drift check has already reported (#75).
    p._drift_reported = set()
    p._fabric_label_unapplied_reported = set()
    p._fabric_label_blind_set_done = False
    return p


class FakeFuture:
    def __init__(self, exc=None, value=None):
        self._exc = exc
        self._value = value

    def result(self, timeout=None):
        if self._exc is not None:
            raise self._exc
        return self._value


class FakeRuntime:
    def __init__(self, future):
        self._future = future

    def submit(self, coro):
        if hasattr(coro, "close"):
            coro.close()  # we won't run it; avoid "never awaited"
        return self._future


# ---------------------------------------------------------------------------
# Action → Matter command bridge (timeout / error → setErrorStateOnServer)
# ---------------------------------------------------------------------------
def _dev():
    d = SimpleNamespace(name="Plug")
    d.error = None
    d.setErrorStateOnServer = lambda v: setattr(d, "error", v)
    return d


def test_send_command_timeout_sets_timeout_error(plug):
    from protocol import MatterCommand
    plug.runtime = FakeRuntime(FakeFuture(exc=FuturesTimeoutError()))
    plug.matter = Mock()
    dev = _dev()
    assert plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), dev) is False
    assert dev.error == "timeout"
    plug.logger.error.assert_called()


def test_send_command_failure_sets_cmd_failed(plug):
    from protocol import MatterCommand
    plug.runtime = FakeRuntime(FakeFuture(exc=ValueError("boom")))
    plug.matter = Mock()
    dev = _dev()
    assert plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), dev) is False
    assert dev.error == "cmd failed"


def test_send_command_noop_when_runtime_missing(plug):
    from protocol import MatterCommand
    plug.runtime = None
    dev = _dev()
    plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), dev)  # must not raise
    assert dev.error is None


def test_send_command_not_started_warns_naming_device(plug):
    """#383: a command pressed before the Matter connection is up must leave a trail."""
    from protocol import MatterCommand
    plug.runtime = None
    plug.matter = None
    dev = _dev()
    assert plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), dev) is False
    plug.logger.warning.assert_called_once()
    text = plug.logger.warning.call_args[0][0] % plug.logger.warning.call_args[0][1:]
    assert "Plug" in text and "not sent" in text and "not started" in text


def test_send_command_not_started_when_only_matter_missing_warns(plug):
    from protocol import MatterCommand
    plug.runtime = FakeRuntime(FakeFuture(value=None))
    plug.matter = None
    assert plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), _dev()) is False
    plug.logger.warning.assert_called_once()


class SeqRuntime:
    """Hands out one future per submit, in order, like successive commands."""

    def __init__(self, *futures):
        self._futures = list(futures)

    def submit(self, coro):
        if hasattr(coro, "close"):
            coro.close()
        return self._futures.pop(0)


def _tracking_dev(flag=""):
    """A device whose flag changes are recorded; ``cleared`` counts clears.

    The device never raises: an assertion raised inside a device call could be swallowed
    by production's broad ``except`` clauses, so the test asserts on the record instead.
    """
    d = SimpleNamespace(name="Thermostat", errorState=flag, error=flag or None, cleared=0)

    def set_error(value):
        d.errorState = value or ""
        d.error = value
        if not value:
            d.cleared += 1
    d.setErrorStateOnServer = set_error
    return d


def _write_plug(plug, result):
    plug.runtime = FakeRuntime(FakeFuture(value=result))
    plug.matter = Mock()
    return plug


def _write():
    from protocol import MatterWrite
    return MatterWrite(1, 1, 6, 0, 1)


# REAL frame captured from matter-server 1.6.1 writing a read-only attribute.
REFUSED = {"Path": {"EndpointId": 1, "ClusterId": 6, "AttributeId": 0}, "Status": 136}
OK_ENTRY = {"Path": {"EndpointId": 1, "ClusterId": 6, "AttributeId": 0}, "Status": 0}


def _error_text(plug):
    plug.logger.error.assert_called_once()
    args = plug.logger.error.call_args[0]
    return args[0] % args[1:]


def _warning_text(plug):
    plug.logger.warning.assert_called_once()
    args = plug.logger.warning.call_args[0]
    return args[0] % args[1:]


@pytest.mark.parametrize("result, shown", [
    ([REFUSED], "136"),
    ([{"Path": {}, "Status": 0, "ClusterStatus": 77}], "77"),
    ([{"Path": {}, "Status": "ConstraintError"}], "ConstraintError"),
    ([{"Path": {}, "Status": {"code": 135}}], "135"),
    ([{"Path": {}, "Status": 0, "ClusterStatus": "bad"}], "bad"),
    ({"Status": 135}, "135"),
])
def test_refused_write_is_logged_flagged_and_returns_false(plug, result, shown):
    """#395: matter-server reports a device-refused write as a NORMAL result."""
    _write_plug(plug, result)
    dev = _tracking_dev("timeout")  # the assert below proves the REFUSAL wrote "cmd failed"
    assert plug._send_matter_command(_write(), dev) is False
    text = _error_text(plug)
    assert "Thermostat" in text and "refused" in text and shown in text and "1/6/0" in text
    assert dev.error == "cmd failed"
    assert dev.cleared == 0


@pytest.mark.parametrize("result", [[OK_ENTRY, REFUSED], [REFUSED, OK_ENTRY]])
def test_mixed_write_result_is_a_failure_in_either_order(plug, result):
    _write_plug(plug, result)
    dev = _tracking_dev()
    assert plug._send_matter_command(_write(), dev) is False
    assert "136" in _error_text(plug)
    assert dev.error == "cmd failed"
    assert dev.cleared == 0


def test_null_cluster_status_counts_as_absent(plug):
    """A future server may serialise a missing ClusterStatus as null; that is not a refusal."""
    _write_plug(plug, [dict(OK_ENTRY, ClusterStatus=None)])
    dev = _tracking_dev("cmd failed")
    assert plug._send_matter_command(_write(), dev) is True
    assert dev.cleared == 1
    plug.logger.error.assert_not_called()
    plug.logger.warning.assert_not_called()


def test_null_cluster_status_does_not_hide_a_refusal(plug):
    _write_plug(plug, [dict(REFUSED, ClusterStatus=None)])
    dev = _tracking_dev()
    assert plug._send_matter_command(_write(), dev) is False
    assert dev.error == "cmd failed"


def test_accepted_write_clears_stale_flag(plug):
    """No regression: a fully accepted write still clears an old flag."""
    _write_plug(plug, [OK_ENTRY, dict(OK_ENTRY, ClusterStatus=0)])
    dev = _tracking_dev("cmd failed")
    assert plug._send_matter_command(_write(), dev) is True
    assert dev.error == "" and dev.cleared == 1
    plug.logger.warning.assert_not_called()
    plug.logger.error.assert_not_called()


UNRECOGNISED = [
    None, [], "ok", 5, {}, {"Status": 0}, ["junk"], [None], [{"Path": {}}],
    [{"Status": True}], [OK_ENTRY, "junk"], [{"Status": 0, "ClusterStatus": True}],
]


@pytest.mark.parametrize("result", UNRECOGNISED)
def test_unrecognised_write_result_warns_and_keeps_an_existing_flag(plug, result):
    """We cannot tell: warn, do NOT clear a flag, return True (the write may have worked)."""
    _write_plug(plug, result)
    dev = _tracking_dev("cmd failed")
    assert plug._send_matter_command(_write(), dev) is True
    text = _warning_text(plug)
    assert "Thermostat" in text and "1/6/0" in text and repr(result) in text
    assert dev.error == "cmd failed" and dev.cleared == 0
    plug.logger.error.assert_not_called()


@pytest.mark.parametrize("result", UNRECOGNISED)
def test_unrecognised_write_result_sets_no_new_flag(plug, result):
    _write_plug(plug, result)
    dev = _tracking_dev()
    assert plug._send_matter_command(_write(), dev) is True
    plug.logger.warning.assert_called_once()
    assert dev.error is None and dev.cleared == 0


def test_unrecognised_write_result_repr_is_truncated(plug):
    _write_plug(plug, ["x" * 5000])
    plug._send_matter_command(_write(), _tracking_dev())
    assert len(_warning_text(plug)) < 600


def test_classifier_failure_is_not_reported_as_a_device_failure(plug):
    """A bug in the classifier must not flag a device whose write was sent fine."""
    _write_plug(plug, [OK_ENTRY])
    plug._classify_write_result = Mock(side_effect=RuntimeError("classifier bug"))
    dev = _tracking_dev("cmd failed")
    assert plug._send_matter_command(_write(), dev) is True
    assert dev.error == "cmd failed" and dev.cleared == 0   # neither cleared nor re-flagged
    plug.logger.error.assert_not_called()
    assert "classifier bug" in _warning_text(plug)


def test_write_timeout_sets_timeout_error(plug):
    plug.runtime = FakeRuntime(FakeFuture(exc=FuturesTimeoutError()))
    plug.matter = Mock()
    dev = _tracking_dev()
    assert plug._send_matter_command(_write(), dev) is False
    assert dev.error == "timeout"


def test_write_failure_sets_cmd_failed(plug):
    plug.runtime = FakeRuntime(FakeFuture(exc=ValueError("boom")))
    plug.matter = Mock()
    dev = _tracking_dev()
    assert plug._send_matter_command(_write(), dev) is False
    assert dev.error == "cmd failed"


def test_cluster_command_result_is_never_inspected(plug):
    """Only attribute writes carry a Status list; a command's result is left alone."""
    from protocol import MatterCommand
    plug.runtime = FakeRuntime(FakeFuture(value=[REFUSED]))
    plug.matter = Mock()
    assert plug._send_matter_command(MatterCommand(1, 1, 6, "On", {}), _dev()) is True
    plug.logger.warning.assert_not_called()


def _two_commands():
    from protocol import MatterCommand
    return [MatterCommand(1, 1, 768, "MoveToColorTemperature", {}), MatterCommand(1, 1, 8, "MoveToLevel", {})]


@pytest.mark.parametrize("first", [FakeFuture(exc=FuturesTimeoutError()), FakeFuture(exc=ValueError("boom"))])
def test_composite_first_fails_second_succeeds_both_sent_and_device_flagged(plug, first):
    """#390: every command is still sent, and a later success cannot clear the failure."""
    plug.runtime = SeqRuntime(first, FakeFuture(value=None))
    plug.matter = Mock()
    dev = _tracking_dev()
    plug._send_built_commands(_two_commands(), dev)
    assert plug.matter.send_command.call_count == 2
    assert dev.error == "cmd failed"


def test_composite_on_a_snapshot_device_ends_with_the_flag_set(plug):
    """Real Indigo devices are snapshots: errorState never changes, so only the calls count."""
    plug.runtime = SeqRuntime(FakeFuture(exc=ValueError("boom")), FakeFuture(value=None))
    plug.matter = Mock()
    calls = []
    dev = SimpleNamespace(name="Lamp", errorState="", setErrorStateOnServer=calls.append)
    plug._send_built_commands(_two_commands(), dev)
    assert plug.matter.send_command.call_count == 2
    assert calls and calls[-1] == "cmd failed"


def test_composite_first_ok_second_fails_is_flagged(plug):
    plug.runtime = SeqRuntime(FakeFuture(value=None), FakeFuture(exc=FuturesTimeoutError()))
    plug.matter = Mock()
    dev = _tracking_dev()
    plug._send_built_commands(_two_commands(), dev)
    assert plug.matter.send_command.call_count == 2
    assert dev.error == "timeout"


def test_composite_all_succeed_sends_both_and_clears_flag(plug):
    """No regression: every command is sent and the real success path still clears the flag."""
    plug.runtime = SeqRuntime(FakeFuture(value=None), FakeFuture(value=None))
    plug.matter = Mock()
    dev = _tracking_dev("cmd failed")
    plug._send_built_commands(_two_commands(), dev)
    assert plug.matter.send_command.call_count == 2
    assert dev.error == ""


def test_composite_not_started_sends_nothing_and_does_not_reflag(plug):
    plug.runtime = None
    dev = _tracking_dev()
    plug._send_built_commands(_two_commands(), dev)
    assert dev.error is None


# ---------------------------------------------------------------------------
# Universal actions (Request Status / Energy Update / Energy Reset / Beep)
# ---------------------------------------------------------------------------
def _universal_plug(plug):
    plug.runtime = FakeRuntime(FakeFuture(value=None))
    plug.matter = Mock()
    return plug


@pytest.mark.parametrize("act", ["RequestStatus", "EnergyUpdate"])
def test_action_universal_status_and_update_refresh_node(plug, mock_indigo_base, act):
    _universal_plug(plug)
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=getattr(mock_indigo_base.kUniversalAction, act))
    plug.actionControlUniversal(action, dev)
    plug.matter.interview_node.assert_called_once_with(5)


def test_action_universal_energy_reset_is_noop_with_notice(plug, mock_indigo_base):
    _universal_plug(plug)
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.EnergyReset)
    plug.actionControlUniversal(action, dev)
    plug.matter.interview_node.assert_not_called()
    plug.logger.info.assert_called()


def test_action_universal_refresh_noop_without_node_id(plug, mock_indigo_base):
    _universal_plug(plug)
    dev = _dev()
    dev.pluginProps = {}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.RequestStatus)
    plug.actionControlUniversal(action, dev)  # must not raise
    plug.matter.interview_node.assert_not_called()


def test_action_universal_refresh_timeout_logs_and_sets_error(plug, mock_indigo_base):
    plug.runtime = FakeRuntime(FakeFuture(exc=FuturesTimeoutError()))
    plug.matter = Mock()
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.RequestStatus)
    plug.actionControlUniversal(action, dev)
    plug.logger.error.assert_called()
    assert dev.error == "timeout"


def test_action_universal_refresh_failure_logs_and_sets_error(plug, mock_indigo_base):
    plug.runtime = FakeRuntime(FakeFuture(exc=ValueError("boom")))
    plug.matter = Mock()
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.EnergyUpdate)
    plug.actionControlUniversal(action, dev)
    plug.logger.error.assert_called()
    assert dev.error == "cmd failed"


def test_action_universal_noop_when_runtime_missing(plug, mock_indigo_base):
    plug.runtime = None
    plug.matter = Mock()
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.RequestStatus)
    plug.actionControlUniversal(action, dev)  # must not raise
    plug.matter.interview_node.assert_not_called()


def test_action_universal_unknown_action_ignored(plug, mock_indigo_base):
    _universal_plug(plug)
    dev = _dev()
    dev.pluginProps = {"nodeId": "5"}
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.Beep)
    plug.actionControlUniversal(action, dev)
    plug.matter.interview_node.assert_not_called()


# ---------------------------------------------------------------------------
# Status body
# ---------------------------------------------------------------------------
def test_status_body_ready(plug):
    plug.matter = SimpleNamespace(
        connected=True,
        server_info={"sdk_version": "matter-server/0.6.2", "fabric_id": "0xAB"},
    )
    plug.device_sync.node_count = lambda: 3
    body = plug._status_body()
    assert body["ready"] is True
    assert body["matterServerVersion"] == "matter-server/0.6.2"
    assert body["fabricId"] == "0xAB"
    assert body["nodeCount"] == 3
    assert body["controllerVersion"] == "2026.0.1"
    assert "error" not in body and "message" not in body


def test_status_body_not_ready_when_disconnected(plug):
    plug.matter = SimpleNamespace(connected=False, server_info=None,
                                  uri="ws://localhost:5580/ws")
    plug.device_sync.node_count = lambda: 0
    body = plug._status_body()
    assert body["ready"] is False
    assert body["matterServerVersion"] == "unknown"
    # API.md §3.1: the 503 body carries the error envelope Domio reads
    assert body["error"] == "matter_server_unreachable"
    assert body["message"] == "Cannot reach matter-server at ws://localhost:5580/ws"


# ---------------------------------------------------------------------------
# Request parsing + reply envelope
# ---------------------------------------------------------------------------
def test_parse_request_extracts_method_path_query(plugin_mod):
    action = SimpleNamespace(props={
        "incoming_request_method": "POST",
        "file_path": ["job-1"],
        "url_query_args": {"setupCode": "123"},
        "body_params": {"suggestedName": "X"},
    })
    method, path_args, query = plugin_mod.Plugin._parse_request(action)
    assert method == "POST"
    assert path_args == ["job-1"]
    assert query == {"setupCode": "123", "suggestedName": "X"}


def test_reply_serialises_to_indigo_dict(plugin_mod):
    reply = plugin_mod.Plugin._reply(202, {"jobId": "abc"})
    assert reply["status"] == 202
    assert reply["headers"]["Content-Type"] == "application/json"
    assert json.loads(reply["content"]) == {"jobId": "abc"}


def test_http_status_handler_returns_reply(plug):
    plug.http.status = lambda: (200, {"ready": True})
    reply = plug.http_status(SimpleNamespace(props={}))
    assert reply["status"] == 200
    assert json.loads(reply["content"])["ready"] is True


# ---------------------------------------------------------------------------
# Decommission error mapping (the C3 fix)
# ---------------------------------------------------------------------------
def test_decommission_sync_timeout_raises_unavailable(plug):
    from http_handlers import MatterUnavailable
    plug.matter = Mock()  # past the not-connected guard, so the timeout path is what's tested
    plug.runtime = FakeRuntime(FakeFuture(exc=FuturesTimeoutError()))
    with pytest.raises(MatterUnavailable):
        plug._decommission_sync(42)


def test_decommission_sync_matter_none_raises_unavailable(plug):
    # runtime up but WS client not yet assigned (startup race): must 503, not
    # misread the AttributeError as "device offline" and delete devices anyway.
    from http_handlers import MatterUnavailable
    plug.matter = None
    plug.runtime = FakeRuntime(FakeFuture(value=None))
    with pytest.raises(MatterUnavailable):
        plug._decommission_sync(42)


def test_decommission_sync_no_runtime_raises_unavailable(plug):
    from http_handlers import MatterUnavailable
    plug.runtime = None
    with pytest.raises(MatterUnavailable):
        plug._decommission_sync(42)


def test_decommission_inner_offline_reports_fabric_not_removed(plug):
    async def scenario():
        async def boom(node_id):
            raise ConnectionError("offline")
        plug.matter = SimpleNamespace(remove_node=boom)
        plug.device_sync.knows_node = lambda nid: True
        plug.device_sync.delete_node = lambda nid, forget=True: [111]
        result = await plug._decommission(42)
        assert result["fabricRemoved"] is False
        assert result["removedIndigoDeviceIds"] == [111]
        assert result["nodeId"] == "0x2A"
    asyncio.run(scenario())


def test_decommission_treats_node_not_exists_as_already_removed(plug):
    """A node matter-server does not have needs no RemoveFabric — the goal is met.

    Treating ServerErrorCode.NodeNotExists (5) as a failure was a trap: the node stayed
    in the picker, every retry failed identically with "Node N does not exist", and the
    dialog told the user to retry "once the device is reachable" about a device that
    could never make that come true. Hit whenever matter-server's node list and the
    plugin's index disagree — a decommission from another admin, a fabric restored from
    an older backup, or the duplicate-server cutover in #182.
    """
    from protocol import ProtocolError

    forgotten = {}

    async def scenario():
        async def gone(node_id):
            raise ProtocolError(5, f"Node {node_id} does not exist")
        plug.matter = SimpleNamespace(remove_node=gone)
        plug.device_sync.knows_node = lambda nid: True

        def delete_node(nid, forget=True):
            forgotten["forget"] = forget
            return []                      # devices already deleted by hand
        plug.device_sync.delete_node = delete_node
        result = await plug._decommission(38)
        assert result["fabricRemoved"] is True      # reported as removed…
        assert result["nodeId"] == "0x26"
        assert result["removedIndigoDeviceIds"] == []
        return result

    asyncio.run(scenario())
    # …and forgotten, so it leaves the picker instead of being offered for ever.
    assert forgotten["forget"] is True


def test_decommission_still_reports_failure_for_a_non_missing_node_error(plug):
    """Only NodeNotExists is benign. Any other matter-server error must NOT forget the
    node — doing so would drop a still-commissioned device out of the only UI that can
    remove it."""
    from protocol import ProtocolError

    forgotten = {}

    async def scenario():
        async def busy(node_id):
            raise ProtocolError(3, "NodeNotReady")   # a real, retryable failure
        plug.matter = SimpleNamespace(remove_node=busy)
        plug.device_sync.knows_node = lambda nid: True

        def delete_node(nid, forget=True):
            forgotten["forget"] = forget
            return [111]
        plug.device_sync.delete_node = delete_node
        result = await plug._decommission(42)
        assert result["fabricRemoved"] is False
    asyncio.run(scenario())
    assert forgotten["forget"] is False


def test_decommission_inner_unknown_unreachable_returns_none(plug):
    async def scenario():
        async def boom(node_id):
            raise ConnectionError("offline")
        plug.matter = SimpleNamespace(remove_node=boom)
        plug.device_sync.knows_node = lambda nid: False   # never heard of it
        plug.device_sync.delete_node = lambda nid, forget=True: []  # no devices either
        result = await plug._decommission(999)
        assert result is None  # → 404 unknown node
    asyncio.run(scenario())


def test_get_matter_nodes_renders_a_real_device_less_node_end_to_end(plug, mock_logger, monkeypatch):
    """Ties the two halves of the picker together with no stub in between.

    Both existing picker tests stub list_nodes, and the DeviceSync tests assert
    (53, []) is producible — but nothing proved the real producer feeds the real
    renderer. Before the #111 fix that gap let a green suite assert a branch
    production code could never reach.
    """
    import device_sync
    from matter_handlers.registry import HandlerRegistry
    real = device_sync.DeviceSync(HandlerRegistry(), mock_logger)
    real.create_from_raw(
        {"node_id": 53, "available": True,
         "attributes": {"0/40/1": "Homebridge", "0/40/3": "Homebridge iCloud",
                        "1/29/0": [{"0": 14}]}},   # bare Aggregator, no children
        "",
    )
    plug.device_sync = real
    options = plug.getMatterNodes()
    assert options == [("53", "(no Indigo devices) — node 0x35")]


def test_decommission_of_known_device_less_node_offline_is_not_reported_unknown(plug):
    """A commissioned empty bridge whose fabric removal fails must not 404.

    removed_ids is ALWAYS empty for a node with no Indigo devices, so the old
    `not removed_ids and not fabric_removed` guard told the user "Unknown node —
    nothing was removed" about a node that was still commissioned, and the
    unconditional forget dropped it from the picker so the decommission could
    never be retried (issue #111 review).
    """
    async def scenario():
        async def boom(node_id):
            raise ConnectionError("offline")
        plug.matter = SimpleNamespace(remove_node=boom)
        plug.device_sync.knows_node = lambda nid: True     # we DO know it
        plug.device_sync.delete_node = lambda nid, forget=True: []   # but it has no devices
        result = await plug._decommission(53)
        assert result is not None                          # not the 404 path
        assert result["fabricRemoved"] is False            # → "retry once reachable"
        assert result["nodeId"] == "0x35"
    asyncio.run(scenario())


def test_decommission_does_not_forget_a_node_whose_fabric_removal_failed(plug):
    """The node must stay listed so the user can retry — the crux of the fix."""
    seen = {}

    async def scenario():
        async def boom(node_id):
            raise ConnectionError("offline")
        plug.matter = SimpleNamespace(remove_node=boom)
        plug.device_sync.knows_node = lambda nid: True
        plug.device_sync.delete_node = lambda nid, forget=True: seen.update(forget=forget) or []
        await plug._decommission(53)
    asyncio.run(scenario())
    assert seen["forget"] is False


def test_decommission_forgets_a_node_that_actually_left_the_fabric(plug):
    seen = {}

    async def scenario():
        async def ok(node_id):
            return None
        plug.matter = SimpleNamespace(remove_node=ok)
        plug.device_sync.knows_node = lambda nid: True
        plug.device_sync.delete_node = lambda nid, forget=True: seen.update(forget=forget) or []
        result = await plug._decommission(53)
        assert result["fabricRemoved"] is True
    asyncio.run(scenario())
    assert seen["forget"] is True


def test_on_disconnected_marks_all_unreachable(plug):
    plug.device_sync = Mock()
    plug._on_disconnected()
    plug.device_sync.mark_all_unreachable.assert_called_once()


def test_resync_failure_does_not_reconcile(plug):
    # if get_nodes raises, reconcile_all must NOT run — so unreachable flags set
    # on disconnect are left intact rather than wrongly cleared.
    class BoomMatter:
        async def get_nodes(self):
            raise RuntimeError("ws down")

    plug.matter = BoomMatter()
    plug.device_sync = Mock()
    asyncio.run(plug._resync())
    plug.device_sync.reconcile_all.assert_not_called()


def test_startup_passes_test_net_dcl_through_unpinned(plugin_mod, monkeypatch):
    """startup() force-pins four connection keys in managed mode; the attestation flag
    must NOT join them — the user's choice has to reach the server args verbatim.

    Without this, adding ``enableTestNetDcl`` to that pinning block would either relax
    attestation for everyone or kill the feature outright, and no other test would fail.
    """
    seen = {}

    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            pass

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    # Patched so no real ServerProcess touches the real $HOME.
    monkeypatch.setattr(plugin_mod, "ServerProcess",
                        lambda prefs, logger: seen.update(prefs) or Mock())

    for value in (True, False):
        seen.clear()
        p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
        p.logger = Mock()
        p._version = "2026.0.1"
        p._subscribed_to_devices = False
        p.pluginPrefs = _IndigoDict({"serverLocation": "local", "enableTestNetDcl": value})
        p.proto = object()
        p.registry = object()
        p.device_sync = Mock()
        p.runtime = None
        p.server_process = None
        p.startup()
        assert seen["enableTestNetDcl"] is value      # passed through in BOTH directions
        # The four keys that ARE pinned in local mode, by design.
        assert seen["matterServerHost"] == "localhost"
        assert seen["matterServerPort"] == "5580"
        assert seen["matterServerPath"] == "/ws"
        assert seen["matterServerListenAddress"] == "127.0.0.1"


def test_startup_wires_connect_and_disconnect_callbacks(plugin_mod, monkeypatch):
    # a callback-swap (or dropping one) would silently break the whole M8 story;
    # pin that startup passes the right methods to MatterClient.
    captured = {}

    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            captured.update(kw)

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()  # future-like (startup attaches a done-callback)

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    # MUST be patched. pluginPrefs={} resolves to serverLocation "local", so startup()
    # builds a REAL ServerProcess against the real $HOME and calls ensure_installed() —
    # whose preflight-failure path calls uninstall(), deleting the developer's live
    # ~/Library/LaunchAgents/com.simons-plugins.indigo-matter.plist. Running pytest on a
    # machine with the plugin installed would tear down the running server (#104).
    monkeypatch.setattr(plugin_mod, "ServerProcess", lambda *a, **k: Mock())

    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._subscribed_to_devices = False
    p.pluginPrefs = _IndigoDict({})
    p.proto = object()
    p.registry = object()
    p.device_sync = Mock()
    p.runtime = None
    p.server_process = None

    p.startup()
    assert captured["on_connect"] == p._resync
    assert captured["on_disconnect"] == p._on_disconnected
    assert captured["on_event"] == p._on_matter_event
    assert captured["on_late_response"] == p._on_late_matter_response


def test_startup_hands_the_matter_client_the_plugins_own_restart_window(plugin_mod,
                                                                        monkeypatch):
    # #340. The bridge half of this feature has a seam test; the controller half
    # is the one every user meets when they update matter-server, and dropping
    # the kwarg here silently reverts it — five reconnect warnings per update,
    # with nothing else in the suite noticing.
    #
    # Asserted as live behaviour rather than identity: what matters is that the
    # client can SEE the window open and close, not which callable carries it.
    captured = {}

    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            captured.update(kw)

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "ServerProcess", lambda *a, **k: Mock())

    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._subscribed_to_devices = False
    p.pluginPrefs = _IndigoDict({})
    p.proto = object()
    p.registry = object()
    p.device_sync = Mock()
    p.runtime = None
    p.server_process = None
    p._restart_expected_until = 0.0    # __init__ is skipped by Plugin.__new__ above

    p.startup()
    seam = captured["outage_expected"]
    assert seam() is False, "cold: nothing has ordered a restart"
    p._expect_restart()
    assert seam() is True
    p._restart_expected_until = 0.0          # every disarm path zeroes the deadline
    assert seam() is False


def test_startup_wires_knows_node_into_commission_jobs(plugin_mod, monkeypatch):
    # #24: _remove_orphaned_node's "did anything ever adopt this node" check
    # needs device_sync's real knows_node — dropping this wiring would leave
    # it None and every leftover node would be treated as unclaimed.
    captured = {}

    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            pass

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()

    class FakeCommissionJobs:
        def __init__(self, *a, **kw):
            captured.update(kw)

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", FakeCommissionJobs)
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "ServerProcess", lambda *a, **k: Mock())

    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._subscribed_to_devices = False
    p.pluginPrefs = _IndigoDict({})
    p.proto = object()
    p.registry = object()
    p.device_sync = Mock()
    p.runtime = None
    p.server_process = None

    p.startup()
    assert captured["knows_node"] == p.device_sync.knows_node


def test_startup_wires_node_tombstones(plugin_mod, monkeypatch):
    """Issue #204 review, fix I.2: the WIRING, driven through the real
    startup() rather than asserted on the source — every device_sync test
    above sets ds.node_tombstones directly, so deleting the two wiring lines
    in startup() would leave the whole suite green while the plugin's own
    device_sync never saw a tombstone at all."""
    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            pass

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "ServerProcess", lambda *a, **k: Mock())

    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._subscribed_to_devices = False
    p.pluginPrefs = _IndigoDict({plugin_mod.NODE_TOMBSTONES_PREF: '["42"]', plugin_mod.RETIRED_NODES_PREF: '["52"]'})
    p.proto = object()
    p.registry = object()
    p.device_sync = Mock()
    p.runtime = None
    p.server_process = None

    p.startup()
    assert p.node_tombstones.is_tombstoned(42), \
        "startup() never loaded pluginPrefs into node_tombstones"
    assert p.device_sync.node_tombstones is p.node_tombstones, \
        "startup() never wired node_tombstones into device_sync"
    assert p.retired_nodes.is_tombstoned(52), "startup() never loaded the retired-node set (#364)"
    assert p.device_sync.retired_nodes is p.retired_nodes

# ---------------------------------------------------------------------------
# node_added → commission-job reconcile wiring (#16)
# ---------------------------------------------------------------------------
def test_node_added_event_triggers_job_reconcile(plug):
    import protocol
    plug.jobs = Mock()
    data = {"node_id": 7, "attributes": {}}
    evt = SimpleNamespace(kind=protocol.EVT_NODE_ADDED,
                          raw={"event": "node_added", "data": data})
    plug._on_matter_event(evt)
    plug.device_sync.handle_event.assert_called_once_with(evt)  # devices first
    plug.jobs.reconcile_node_added.assert_called_once_with(data)


def test_device_sync_failure_does_not_starve_reconcile(plug):
    # Stage isolation: handle_event blowing up must not stop the job table's
    # reconcile (which can still recover the job via its own create pass).
    import protocol
    plug.jobs = Mock()
    plug.device_sync.handle_event.side_effect = RuntimeError("device sync blew up")
    data = {"node_id": 7, "attributes": {}}
    evt = SimpleNamespace(kind=protocol.EVT_NODE_ADDED,
                          raw={"event": "node_added", "data": data})
    plug._on_matter_event(evt)  # must not raise
    plug.jobs.reconcile_node_added.assert_called_once_with(data)
    plug.logger.exception.assert_called_once()  # failure surfaced, not swallowed


def test_non_node_added_event_does_not_reconcile(plug):
    import protocol
    plug.jobs = Mock()
    evt = SimpleNamespace(kind=protocol.EVT_ATTRIBUTE_UPDATED, raw={})
    plug._on_matter_event(evt)
    plug.jobs.reconcile_node_added.assert_not_called()


def test_node_added_event_safe_without_jobs(plug):
    # startup not finished (jobs None) — the event path must not blow up
    import protocol
    evt = SimpleNamespace(kind=protocol.EVT_NODE_ADDED, raw={"data": {"node_id": 7}})
    plug._on_matter_event(evt)  # no AttributeError


# ---------------------------------------------------------------------------
# late matter-server response → commission-job feedback wiring (#23)
# ---------------------------------------------------------------------------
def test_late_matter_response_delegates_to_jobs(plug):
    plug.jobs = Mock()
    late = SimpleNamespace(context="commission job abc", error=None, result={"node_id": 7})
    plug._on_late_matter_response(late)
    plug.jobs.note_late_response.assert_called_once_with(late)


def test_late_matter_response_safe_without_jobs(plug):
    # startup not finished (jobs None) — must not blow up, same discipline as
    # _on_matter_event's guard above.
    late = SimpleNamespace(context="commission job abc", error=None, result=None)
    plug._on_late_matter_response(late)  # no AttributeError


# ---------------------------------------------------------------------------
# Fabric backup / restore menu handlers (#26)
# ---------------------------------------------------------------------------
def _storage_with_fabric(tmp_path):
    storage = tmp_path / "appsupport" / "matter-server"
    storage.mkdir(parents=True)
    (storage / "config").write_text("fabric")
    return str(storage)


def test_menu_export_fabric_backup_writes_real_zip(plug, plugin_mod, tmp_path, monkeypatch):
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})
    plug.menuExportFabricBackup()
    # a real archive landed in the sibling backups dir
    backups = fabric_backup.list_backups(storage)
    assert len(backups) == 1
    plug.logger.exception.assert_not_called()
    plug.logger.info.assert_called()


def test_menu_export_fabric_backup_archives_the_BRIDGE_storage_too(
        plug, tmp_path, monkeypatch):
    """⊗ `create_backup`'s only real caller, and its most valuable argument.

    `fabric_backup` is thoroughly tested as a function, but nothing pinned the
    one call site — so deleting `bridge_storage_path=` left the suite green
    while every backup silently lost the export bridge's `identity.json` and
    `endpoint-map.json`. Those are the accessory identities every paired
    ecosystem remembers, and a backup that omits them looks exactly like one
    that does not.
    """
    import fabric_backup
    seen: dict = {}

    def fake_create_backup(storage_path, *, now, logger=None, bridge_storage_path=None):
        seen["bridge"] = bridge_storage_path
        archive = tmp_path / "fabric-x.zip"
        archive.write_bytes(b"x")
        return str(archive)

    monkeypatch.setattr(fabric_backup, "create_backup", fake_create_backup)
    plug.server_process = SimpleNamespace(storage_path=_storage_with_fabric(tmp_path))
    plug.pluginPrefs = _IndigoDict({})

    plug.menuExportFabricBackup()

    assert seen.get("bridge"), "the bridge node's storage dir must be archived too"
    assert seen["bridge"].endswith("bridge-node")


def test_menu_export_fabric_backup_logs_error_on_no_fabric(plug, tmp_path):
    # storage dir missing → create_backup raises FileNotFoundError → handler logs
    # an explicit "no fabric to back up" ERROR and never raises (H5).
    plug.server_process = SimpleNamespace(storage_path=str(tmp_path / "missing"))
    plug.pluginPrefs = _IndigoDict({})
    plug.menuExportFabricBackup()  # must not raise
    plug.logger.error.assert_called()
    # the message must make clear nothing was written
    msg = " ".join(str(a) for c in plug.logger.error.call_args_list for a in c.args)
    assert "nothing was written" in msg.lower()


def test_get_fabric_backups_lists_for_picker(plug, plugin_mod, tmp_path):
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})
    from datetime import datetime, timezone
    archive = fabric_backup.create_backup(storage, now=datetime(2026, 6, 10, 12, 41, 45, tzinfo=timezone.utc))
    options = plug.getFabricBackups()
    assert len(options) == 1
    path, label = options[0]
    assert path == archive
    assert "fabric-20260610T124145Z.zip" in label
    assert "UTC" in label


def test_menu_restore_refuses_in_manual_mode(plug):
    plug.server_process = None
    ok, _vd, errors = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    assert ok is False
    assert "backup" in errors
    plug.logger.warning.assert_called()


def test_menu_restore_requires_confirmation(plug, tmp_path):
    plug.server_process = SimpleNamespace(storage_path=_storage_with_fabric(tmp_path))
    plug.pluginPrefs = _IndigoDict({})
    ok, _vd, errors = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": False}, "restoreFabricBackup")
    assert ok is False
    assert "confirm" in errors


def test_menu_restore_requires_selection(plug, tmp_path):
    plug.server_process = SimpleNamespace(storage_path=_storage_with_fabric(tmp_path))
    plug.pluginPrefs = _IndigoDict({})
    ok, _vd, errors = plug.menuRestoreFabricBackup({"backup": "", "confirm": True}, "restoreFabricBackup")
    assert ok is False
    assert "backup" in errors


def test_menu_restore_success_path(plug, plugin_mod, tmp_path):
    import fabric_backup
    from datetime import datetime, timezone
    storage = _storage_with_fabric(tmp_path)
    archive = fabric_backup.create_backup(storage, now=datetime(2026, 6, 10, 12, 41, 45, tzinfo=timezone.utc))

    calls = []
    plug.server_process = SimpleNamespace(
        storage_path=storage,
        stop=lambda: calls.append("stop") or True,
        start=lambda: calls.append("start") or True,
    )
    plug.pluginPrefs = _IndigoDict({})

    result = plug.menuRestoreFabricBackup({"backup": archive, "confirm": True}, "restoreFabricBackup")
    ok, _vd = result
    assert ok is True
    assert calls == ["stop", "start"]
    plug.logger.exception.assert_not_called()
    # honest messaging: tells the user the server is restarting + the real signal.
    msg = " ".join(str(a) for c in plug.logger.info.call_args_list for a in c.args)
    assert "restarting" in msg.lower()
    assert "reconciled" in msg.lower()


def test_menu_restore_surfaces_error_dict_when_restore_fails(plug, tmp_path):
    import fabric_backup
    from datetime import datetime, timezone
    storage = _storage_with_fabric(tmp_path)
    (Path(storage) / "config").write_text("ORIGINAL-LIVE")
    archive = fabric_backup.create_backup(storage, now=datetime(2026, 6, 10, 12, 41, 45, tzinfo=timezone.utc))

    # start() returns False on the first (real) call → restore fails → rollback →
    # restore_backup raises → handler must surface an errorsDict, NOT report success.
    start_calls = {"n": 0}

    def fake_start():
        start_calls["n"] += 1
        return start_calls["n"] > 1  # first start False, rollback start True

    plug.server_process = SimpleNamespace(
        storage_path=storage,
        stop=lambda: True,
        start=fake_start,
    )
    plug.pluginPrefs = _IndigoDict({})

    ok, _vd, errors = plug.menuRestoreFabricBackup({"backup": archive, "confirm": True}, "restoreFabricBackup")
    assert ok is False
    assert "backup" in errors  # UI shows a dialog
    plug.logger.error.assert_called()
    # original fabric was preserved (rolled back) — not wiped
    assert (Path(storage) / "config").read_text() == "ORIGINAL-LIVE"


# ---------------------------------------------------------------------------
# Restore now wires the bridge node's stop()/start() seam too (#136)
# ---------------------------------------------------------------------------
def _fake_restore_result(archive_path, *, bridge_restored=False, bridge_members=0,
                          bridge_moved_aside_to=None, bridge_started=None):
    return {
        "restored_from": archive_path,
        "moved_aside_to": None,
        "bridge_restored": bridge_restored,
        "bridge_members": bridge_members,
        "bridge_moved_aside_to": bridge_moved_aside_to,
        "bridge_started": bridge_started,
    }


def test_menu_restore_passes_the_bridge_control_and_path(plug, tmp_path, monkeypatch):
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    seen = {}

    def fake_restore_backup(archive_path, storage_path, server_control, *, now, logger=None,
                            bridge_storage_path=None, bridge_control=None):
        seen["bridge_storage_path"] = bridge_storage_path
        seen["bridge_control"] = bridge_control
        return _fake_restore_result(archive_path)

    monkeypatch.setattr(fabric_backup, "restore_backup", fake_restore_backup)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})

    ok, _vd = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")

    assert ok is True
    bridge_path = seen["bridge_storage_path"]
    assert bridge_path.endswith("bridge-node")
    assert os.path.dirname(bridge_path) == os.path.dirname(storage)  # a sibling of storage_path
    control = seen["bridge_control"]
    assert hasattr(control, "stop") and hasattr(control, "start") and hasattr(control, "is_alive")


def test_menu_restore_builds_a_bridge_control_when_the_session_never_exported(plug, tmp_path, monkeypatch):
    import bridge_agent
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    seen = {}

    def fake_restore_backup(archive_path, storage_path, server_control, *, now, logger=None,
                            bridge_storage_path=None, bridge_control=None):
        seen["bridge_control"] = bridge_control
        return _fake_restore_result(archive_path)

    monkeypatch.setattr(fabric_backup, "restore_backup", fake_restore_backup)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})
    assert plug.bridge_process is None

    plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")

    assert isinstance(seen["bridge_control"], bridge_agent.BridgeProcess)
    assert plug.bridge_process is seen["bridge_control"]  # kept, not thrown away


def test_menu_restore_reuses_an_existing_bridge_process(plug, tmp_path, monkeypatch):
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    sentinel = Mock()
    plug.bridge_process = sentinel
    seen = {}

    def fake_restore_backup(archive_path, storage_path, server_control, *, now, logger=None,
                            bridge_storage_path=None, bridge_control=None):
        seen["bridge_control"] = bridge_control
        return _fake_restore_result(archive_path)

    monkeypatch.setattr(fabric_backup, "restore_backup", fake_restore_backup)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})

    plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")

    assert seen["bridge_control"] is sentinel


def test_menu_restore_falls_back_to_no_bridge_control_when_one_cannot_be_built(plug, tmp_path, monkeypatch):
    import bridge_agent
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    seen = {}

    def boom(*_a, **_k):
        raise RuntimeError("no bridge_protocol on this build")

    monkeypatch.setattr(bridge_agent, "BridgeProcess", boom)

    def fake_restore_backup(archive_path, storage_path, server_control, *, now, logger=None,
                            bridge_storage_path=None, bridge_control=None):
        seen["bridge_control"] = bridge_control
        return _fake_restore_result(archive_path)

    monkeypatch.setattr(fabric_backup, "restore_backup", fake_restore_backup)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})

    ok, _vd = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")

    assert ok is True  # a bridge control we can't build never blocks the controller restore
    assert seen["bridge_control"] is None
    plug.logger.warning.assert_called()


def test_menu_restore_never_clears_the_XAC1_latch(plug, tmp_path, monkeypatch):
    """menuRestoreFabricBackup must not call note_agent_stopped() — see plugin.py's
    call-site comment: restore uses stop()/start(), never uninstall(), so the
    XAC1 latch's claim ("this session started the bridge agent") stays true
    whether or not this restore touched a live bridge."""
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    plug.export_bridge = Mock()
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})

    monkeypatch.setattr(fabric_backup, "restore_backup",
                        lambda archive_path, *_a, **_k: _fake_restore_result(archive_path))
    plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    plug.export_bridge.note_agent_stopped.assert_not_called()

    def fake_restore_fail(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(fabric_backup, "restore_backup", fake_restore_fail)
    plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    plug.export_bridge.note_agent_stopped.assert_not_called()


def test_menu_restore_reports_the_bridge_outcome_honestly(plug, tmp_path, monkeypatch):
    import fabric_backup
    storage = _storage_with_fabric(tmp_path)
    plug.server_process = SimpleNamespace(storage_path=storage)
    plug.pluginPrefs = _IndigoDict({})

    monkeypatch.setattr(fabric_backup, "restore_backup",
                        lambda archive_path, *_a, **_k: _fake_restore_result(
                            archive_path, bridge_restored=True, bridge_members=3,
                            bridge_moved_aside_to="/x/bridge-node.pre-restore-1", bridge_started=True))
    ok, _vd = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    assert ok is True
    msg = " ".join(str(a) for c in plug.logger.info.call_args_list for a in c.args)
    assert "bridge" in msg.lower()
    assert "endpoint" in msg.lower()
    assert "drift" in msg.lower()
    # C6: a pre-existing bridge dir must be named, not silently dropped.
    assert "/x/bridge-node.pre-restore-1" in msg

    plug.logger.reset_mock()
    # Force the read-only diagnosis to come back empty so this leg pins the
    # deterministic FALLBACK text rather than a real (environment-dependent)
    # LaunchAgent diagnosis.
    monkeypatch.setattr(plug, "_bridge_agent_diagnosis", lambda: None)
    monkeypatch.setattr(fabric_backup, "restore_backup",
                        lambda archive_path, *_a, **_k: _fake_restore_result(
                            archive_path, bridge_restored=True, bridge_members=3,
                            bridge_moved_aside_to="/x/bridge-node.pre-restore-1", bridge_started=False))
    ok, _vd = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    assert ok is True  # the controller fabric still restored — only the bridge didn't come back
    plug.logger.error.assert_called()
    err_msg = " ".join(str(a) for c in plug.logger.error.call_args_list for a in c.args)
    assert "did not come back up" in err_msg
    assert "Check the bridge node's error log." in err_msg

    # C6 (cb395f8 pin): no pre-existing bridge dir AND the bridge was never
    # stopped for this restore — the BRIDGE line must say nothing rather
    # than "preserved at None" and must not mention "restarted" either.
    # (The FIRST info() call is the pre-existing, out-of-scope controller
    # line — scope this assertion to the bridge-specific call so it is not
    # confused by that unrelated "None".)
    plug.logger.reset_mock()
    monkeypatch.setattr(fabric_backup, "restore_backup",
                        lambda archive_path, *_a, **_k: _fake_restore_result(
                            archive_path, bridge_restored=True, bridge_members=3,
                            bridge_moved_aside_to=None, bridge_started=None))
    ok, _vd = plug.menuRestoreFabricBackup({"backup": "/x.zip", "confirm": True}, "restoreFabricBackup")
    assert ok is True
    bridge_msg = " ".join(str(a) for a in plug.logger.info.call_args_list[-1].args)
    assert "None" not in bridge_msg
    assert "preserved" not in bridge_msg.lower()
    # C11: bridge_started=None (never stopped, so never restarted) reads
    # honestly — no claim that it "has been restarted".
    assert "restarted" not in bridge_msg.lower()


# ---------------------------------------------------------------------------
# Decommission menu (getMatterNodes picker + menuDecommissionDevice)
# ---------------------------------------------------------------------------
def test_get_matter_nodes_empty_when_not_ready(plug):
    plug.device_sync = None
    assert plug.getMatterNodes() == []


def test_get_matter_nodes_labels_values_and_hex_node(plug):
    plug.device_sync.list_nodes = lambda: [(34, ["Study matter plug"]), (35, [])]
    options = plug.getMatterNodes()
    assert options[0] == ("34", "Study matter plug — node 0x22")
    assert options[1][0] == "35"
    assert "(no Indigo devices)" in options[1][1]


# ---------------------------------------------------------------------------
# Manual-commission folder picker (getDeviceFolders + menuCommissionDeviceManually)
# ---------------------------------------------------------------------------
def test_get_device_folders_lists_existing_plus_none(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = [
        SimpleNamespace(id=1, name="Lights"),
        SimpleNamespace(id=2, name="Sensors"),
    ]
    options = plug.getDeviceFolders()
    # Leading no-folder sentinel is the non-empty id "0" — Indigo rejects "".
    assert options[0] == ("0", "(no folder)")
    assert ("1", "Lights") in options
    assert ("2", "Sensors") in options


def test_get_device_folders_ids_are_never_empty_strings(plug, mock_indigo_base):
    # Regression: an empty list id triggers "illegal ID string (ignoring)".
    mock_indigo_base.devices.folders = [SimpleNamespace(id=7, name="Garage")]
    assert all(key != "" for key, _label in plug.getDeviceFolders())


def test_get_device_folders_degrades_to_none_on_error(plug, mock_indigo_base):
    boom = Mock()
    boom.__iter__ = Mock(side_effect=RuntimeError("boom"))
    mock_indigo_base.devices.folders = boom
    assert plug.getDeviceFolders() == [("0", "(no folder)")]
    plug.logger.exception.assert_called()


def test_manual_commission_maps_folder_id_to_room_name(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = [SimpleNamespace(id=5, name="Lights")]
    captured = {}
    plug.jobs = SimpleNamespace(create_job=lambda params: (captured.update(params) or (202, {})))
    ok, _vd = plug.menuCommissionDeviceManually(
        {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": "5"}, "commissionDeviceManually")
    assert ok is True
    assert captured["suggestedRoom"] == "Lights"
    assert captured["setupCode"] == "MT:ABC"


def test_manual_commission_no_folder_maps_to_none(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = [SimpleNamespace(id=5, name="Lights")]
    captured = {}
    plug.jobs = SimpleNamespace(create_job=lambda params: (captured.update(params) or (202, {})))
    for sel in ("0", "", None):
        captured.clear()
        plug.menuCommissionDeviceManually(
            {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": sel}, "commissionDeviceManually")
        assert captured["suggestedRoom"] is None


def test_manual_commission_unknown_folder_id_falls_back_to_none(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = [SimpleNamespace(id=5, name="Lights")]
    captured = {}
    plug.jobs = SimpleNamespace(create_job=lambda params: (captured.update(params) or (202, {})))
    plug.menuCommissionDeviceManually(
        {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": "999"}, "commissionDeviceManually")
    assert captured["suggestedRoom"] is None


# ---------------------------------------------------------------------------
# #226: the raw wire acknowledgment drops to DEBUG; a 202 gets its narrative
# from create_job (tested in test_commission_jobs.py), a 409 gets its own
# human breadcrumb here.
# ---------------------------------------------------------------------------
def test_manual_commission_202_logs_the_wire_line_at_debug_not_info(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = []
    plug.jobs = SimpleNamespace(create_job=lambda params: (202, {"jobId": "abc"}))  # noqa: ARG005
    plug.menuCommissionDeviceManually(
        {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": "0"}, "commissionDeviceManually")
    plug.logger.debug.assert_called_once()
    assert "manual commission" in str(plug.logger.debug.call_args)
    plug.logger.info.assert_not_called()  # create_job (a fake here) owns the 202 narrative


def test_manual_commission_409_logs_a_human_breadcrumb_and_the_wire_line_at_debug(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = []
    plug.jobs = SimpleNamespace(
        create_job=lambda params: (409, {"error": "duplicate", "existingJobId": "abc"}))  # noqa: ARG005
    ok, _vd = plug.menuCommissionDeviceManually(
        {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": "0"}, "commissionDeviceManually")
    assert ok is True  # 409 still closes the dialog without an error
    plug.logger.info.assert_called_once()
    said = str(plug.logger.info.call_args)
    assert "already running" in said
    plug.logger.debug.assert_called_once()
    assert "manual commission" in str(plug.logger.debug.call_args)


def test_manual_commission_400_is_logged_and_explained_in_the_dialog(plug, mock_indigo_base):
    # #227 regression: demoting the wire line to DEBUG had removed the ONLY log
    # output for invalid_setup_code (the single most likely menu failure), and
    # the dialog closed over it with no error field — the exact invisible-failure
    # shape #227 exists to eliminate.
    mock_indigo_base.devices.folders = []
    plug.jobs = SimpleNamespace(create_job=lambda params: (  # noqa: ARG005
        400, {"error": "invalid_setup_code", "message": "Setup code must be an MT:... QR payload"}))
    ok, _vd, errors = plug.menuCommissionDeviceManually(
        {"setupCode": "bad", "suggestedName": "Plug", "folder": "0"}, "commissionDeviceManually")
    assert ok is False
    assert "MT:" in errors["setupCode"]
    plug.logger.error.assert_called_once()
    assert "MT:" in str(plug.logger.error.call_args)
    plug.logger.info.assert_not_called()  # no accept narrative for a rejected request


def test_manual_commission_503_is_logged_and_explained_in_the_dialog(plug, mock_indigo_base):
    mock_indigo_base.devices.folders = []
    plug.jobs = SimpleNamespace(create_job=lambda params: (  # noqa: ARG005
        503, {"error": "matter_server_unreachable", "message": "Not connected to matter-server"}))
    ok, _vd, errors = plug.menuCommissionDeviceManually(
        {"setupCode": "MT:ABC", "suggestedName": "Plug", "folder": "0"}, "commissionDeviceManually")
    assert ok is False
    assert "matter-server" in errors["setupCode"]
    plug.logger.error.assert_called_once()
    assert "matter-server" in str(plug.logger.error.call_args)
    plug.logger.info.assert_not_called()  # no accept narrative for a rejected request


def test_menu_decommission_requires_selection(plug):
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "node" in errors


def test_menu_decommission_requires_confirm(plug):
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "34", "confirm": False}, "decommissionDevice")
    assert ok is False
    assert "confirm" in errors


def test_menu_decommission_rejects_non_numeric_selection(plug):
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "bogus", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "node" in errors


def test_menu_decommission_unavailable_maps_to_dialog_error(plug):
    plug.runtime = None  # _decommission_sync raises MatterUnavailable
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "34", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "node" in errors
    plug.logger.error.assert_called()


def test_menu_decommission_unknown_node_is_dialog_error(plug):
    plug.matter = Mock()
    plug.runtime = FakeRuntime(FakeFuture(value=None))
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "999", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "node" in errors


def test_menu_decommission_success_logs_and_closes(plug):
    plug.matter = Mock()
    plug.runtime = FakeRuntime(FakeFuture(value={
        "nodeId": "0x22", "removedIndigoDeviceIds": [678761951], "fabricRemoved": True}))
    ok, _vd = plug.menuDecommissionDevice({"node": "34", "confirm": True}, "decommissionDevice")
    assert ok is True
    plug.logger.info.assert_called()


def test_menu_decommission_passes_selected_node_id(plug):
    # Destructive action: a refactor that hands the wrong variable to
    # _decommission_sync would decommission the wrong physical device.
    plug._decommission_sync = Mock(return_value={
        "nodeId": "0x22", "removedIndigoDeviceIds": [1], "fabricRemoved": True})
    ok, _vd = plug.menuDecommissionDevice({"node": "34", "confirm": True}, "decommissionDevice")
    assert ok is True
    plug._decommission_sync.assert_called_once_with(34)  # int, not "34"


def test_menu_decommission_unexpected_error_is_dialog_error(plug):
    # _decommission_sync's contract: None → unknown, MatterUnavailable → 503,
    # OTHER → caller's problem. The menu must catch it, log it, and keep the
    # dialog open — not dump a raw traceback into Indigo's UI thread.
    plug.matter = Mock()
    plug.runtime = FakeRuntime(FakeFuture(exc=KeyError("index corrupted")))
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "34", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "node" in errors
    plug.logger.exception.assert_called()


# ---------------------------------------------------------------------------
# issue #204 / ADR-0008 — "Recreate Matter node devices…" and deviceDeleted
# ---------------------------------------------------------------------------

def test_menu_recreate_node_devices_clears_tombstones_and_reconciles(plug):
    plug.device_sync = Mock()
    plug.device_sync.node_tombstones.clear_all.return_value = 2
    plug.runtime = FakeRuntime(FakeFuture(value=None))
    plug.menuRecreateNodeDevices()
    plug.device_sync.node_tombstones.clear_all.assert_called_once()
    msg = " ".join(str(a) for a in plug.logger.info.call_args.args)
    assert "2" in msg
    # Fix B: _resync swallows its own exceptions, so this handler can never
    # know a reconcile actually recreated anything — it must not claim it did.
    assert "has been recreated" not in msg


def test_menu_recreate_node_devices_submission_failure_still_leaves_tombstones_cleared(plug):
    """Issue #204 review, fix B: Plugin._resync catches every exception itself
    and logs "resync incomplete" rather than raising, so the only way this
    handler's except branch fires is runtime.submit/.result failing outright
    (timeout, submission failure) — never a real reconcile error. Clearing
    first and reconciling second means that failure must not look like the
    request itself failed — the next successful reconnect picks up where
    this left off."""
    plug.device_sync = Mock()
    plug.device_sync.node_tombstones.clear_all.return_value = 1
    plug.runtime = FakeRuntime(FakeFuture(exc=RuntimeError("submit timed out")))
    plug.menuRecreateNodeDevices()
    plug.device_sync.node_tombstones.clear_all.assert_called_once()
    assert plug.logger.error.called


def test_menu_recreate_node_devices_no_tombstones_object_is_a_quiet_noop(plug):
    plug.device_sync = Mock()
    plug.device_sync.node_tombstones = None
    plug.runtime = Mock()
    plug.menuRecreateNodeDevices()
    plug.runtime.submit.assert_not_called()


def test_menu_recreate_node_devices_zero_tombstones_skips_the_reconcile(plug):
    """Fix B: no tombstones to clear means nothing to recreate — the handler
    must not block the UI thread for up to RECONCILE_TIMEOUT on a no-op."""
    plug.device_sync = Mock()
    plug.device_sync.node_tombstones.clear_all.return_value = 0
    plug.runtime = Mock()
    plug.menuRecreateNodeDevices()
    plug.runtime.submit.assert_not_called()
    msg = " ".join(str(a) for a in plug.logger.info.call_args.args)
    assert "nothing to recreate" in msg


def test_save_node_tombstones_commits_through_indigo(plug, plugin_mod):
    import sys
    plug._save_node_tombstones('["42"]')
    assert plug.pluginPrefs[plugin_mod.NODE_TOMBSTONES_PREF] == '["42"]'
    assert sys.modules["indigo"].server.savePluginPrefs.called


def test_save_retired_nodes_commits_through_indigo(plug, plugin_mod):
    import sys
    plug._save_retired_nodes('["52"]')
    assert plug.pluginPrefs[plugin_mod.RETIRED_NODES_PREF] == '["52"]'
    assert sys.modules["indigo"].server.savePluginPrefs.called


def test_device_deleted_routes_matterNode_to_note_node_device_deleted(plug):
    plug.exports = None
    dev = SimpleNamespace(id=555, name="Node 77", deviceTypeId="matterNode",
                          pluginProps={"nodeId": "77"})
    plug.deviceDeleted(dev)
    plug.device_sync.note_node_device_deleted.assert_called_once_with(77, 555)


def test_device_deleted_ignores_non_matterNode_types(plug):
    plug.exports = None
    dev = SimpleNamespace(id=556, name="Relay", deviceTypeId="matterRelay",
                          pluginProps={"nodeId": "77"})
    plug.deviceDeleted(dev)
    plug.device_sync.note_node_device_deleted.assert_not_called()


def test_device_deleted_matterNode_without_node_id_prop_is_a_noop(plug):
    plug.exports = None
    dev = SimpleNamespace(id=557, name="Node ?", deviceTypeId="matterNode", pluginProps={})
    plug.deviceDeleted(dev)
    plug.device_sync.note_node_device_deleted.assert_not_called()


def test_device_deleted_matterNode_survives_a_device_sync_exception(plug):
    plug.exports = None
    plug.device_sync.note_node_device_deleted.side_effect = RuntimeError("boom")
    dev = SimpleNamespace(id=558, name="Node X", deviceTypeId="matterNode",
                          pluginProps={"nodeId": "9"})
    plug.deviceDeleted(dev)  # must not raise
    assert plug.logger.exception.called


def test_menu_decommission_offline_is_dialog_error_and_warns_resurrection(plug):
    # remove_node failed → fabric NOT removed → node still in matter-server →
    # reconcile will recreate the deleted Indigo devices. A half-done removal
    # must NOT close the dialog as success — the user would believe the device
    # is gone, then watch it reappear.
    plug.matter = Mock()
    plug.runtime = FakeRuntime(FakeFuture(value={
        "nodeId": "0x22", "removedIndigoDeviceIds": [678761951], "fabricRemoved": False}))
    ok, _vd, errors = plug.menuDecommissionDevice({"node": "34", "confirm": True}, "decommissionDevice")
    assert ok is False
    assert "reappear" in errors["node"]
    plug.logger.warning.assert_called()
    assert "reappear" in plug.logger.warning.call_args[0][0]


def test_get_matter_nodes_never_raises_into_dialog(plug):
    # A list-callback exception breaks the whole dialog with only a raw
    # traceback to explain it. Degrade to an empty picker + log instead
    # (same contract as getFabricBackups).
    plug.device_sync.list_nodes = Mock(side_effect=RuntimeError("boom"))
    assert plug.getMatterNodes() == []
    plug.logger.exception.assert_called()


def test_menu_commission_manually_not_ready_surfaces_dialog_error(plug):
    # jobs is None during startup: the dialog must say why OK did nothing.
    plug.jobs = None
    ok, _vd, errors = plug.menuCommissionDeviceManually({"setupCode": "MT:X"}, "commissionDeviceManually")
    assert ok is False
    assert "setupCode" in errors
    plug.logger.warning.assert_called()


# ---------------------------------------------------------------------------
# Fabric label (set_default_fabric_label on connect)
# ---------------------------------------------------------------------------
class LabelMatter:
    """Async matter fake for the _resync/_assert_fabric_label path.

    Models the real server (1.2.2 / 1.6.1, measured for #397): ``server_info`` carries NO
    fabric_label key; the label is read with the ``get_fabric_label`` command, which answers
    ``{"fabric_label": <value>}``. ``applies=False`` models a server that answers the set
    with success but keeps its label (pinned by ``--default-fabric-label`` or owned by
    another connection).
    """

    def __init__(self, server_label, applies=True):
        self.server_info = {"sdk_version": "matter-server/1.6.1 (matter.js/0.18.1)"}
        self.label = server_label
        self.applies = applies
        self.label_calls = []
        self.get_calls = 0

    async def get_fabric_label(self):
        self.get_calls += 1
        return {"fabric_label": self.label}

    async def set_default_fabric_label(self, label):
        self.label_calls.append(label)
        if self.applies:
            self.label = label

    async def get_nodes(self):
        return []


def _info_texts(plug):
    return [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0] for c in plug.logger.info.call_args_list]


def _label_warnings(plug):
    return [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0] for c in plug.logger.warning.call_args_list
            if "fabric label" in c.args[0]]


def test_fabric_label_set_when_server_differs(plug):
    # matter-server's default label is 'HomeAssistant' — vendor apps would list
    # the Indigo fabric as Home Assistant. Default pref must rename it to Indigo.
    plug.matter = LabelMatter("HomeAssistant")
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]
    plug.device_sync.reconcile_all.assert_called_once()  # and reconcile still ran


def test_fabric_label_differing_logs_the_true_previous_value(plug):
    plug.matter = LabelMatter("HomeAssistant")
    asyncio.run(plug._resync())
    assert ['fabric label set to "Indigo" (was "HomeAssistant")'] == [
        t for t in _info_texts(plug) if "fabric label" in t]
    assert _label_warnings(plug) == []


def test_fabric_label_not_resent_when_already_correct(plug):
    # set_default_fabric_label pushes UpdateFabricLabel to every node — don't
    # spam per-device writes on every reconnect when nothing changed. The set raises
    # AssertionError, but the broad except absorbs it, so that alone proves nothing:
    # assert_not_called() below is what catches a regression.
    plug.matter = LabelMatter("Indigo")
    plug.matter.set_default_fabric_label = AsyncMock(side_effect=AssertionError("set must not be sent"))
    asyncio.run(plug._resync())
    plug.matter.set_default_fabric_label.assert_not_called()
    assert [t for t in _info_texts(plug) if "fabric label" in t] == []
    assert _label_warnings(plug) == []


def test_fabric_label_not_read_from_server_info(plug):
    # The real server_info has no fabric_label key; a stale/invented one must not
    # be believed over get_fabric_label.
    plug.matter = LabelMatter("HomeAssistant")
    plug.matter.server_info["fabric_label"] = "Indigo"
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]


def test_fabric_label_pref_respected_truncated_and_blank_falls_back(plug):
    plug.matter = LabelMatter("HomeAssistant")
    plug.pluginPrefs = _IndigoDict({"fabricLabel": "  My Smart Castle Automation Server XL  "})
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["My Smart Castle Automation Serve"]  # 32 chars
    plug.matter = LabelMatter("HomeAssistant")
    plug.pluginPrefs = _IndigoDict({"fabricLabel": "   "})
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]


def test_fabric_label_accepted_but_not_applied_warns_once_across_connects(plug):
    plug.matter = LabelMatter("HomeAssistant", applies=False)
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]          # refused once, not re-sent on the next connect
    warnings = _label_warnings(plug)
    assert len(warnings) == 1
    assert '"HomeAssistant"' in warnings[0] and "--default-fabric-label" in warnings[0]
    assert "another connection" in warnings[0]
    assert [t for t in _info_texts(plug) if "fabric label set" in t] == []   # never claims success
    plug.device_sync.reconcile_all.assert_called()


def test_fabric_label_not_applied_warns_again_for_a_different_observed_label(plug):
    plug.matter = LabelMatter("HomeAssistant", applies=False)
    asyncio.run(plug._resync())
    plug.matter.label = "Other"
    asyncio.run(plug._resync())
    assert len(_label_warnings(plug)) == 2
    assert plug.matter.label_calls == ["Indigo", "Indigo"]


def test_fabric_label_changed_preference_rearms_the_attempt_and_the_warning(plug):
    plug.matter = LabelMatter("HomeAssistant", applies=False)
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    plug.pluginPrefs = _IndigoDict({"fabricLabel": "Castle"})
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo", "Castle"]
    warnings = _label_warnings(plug)
    assert len(warnings) == 2 and '"Castle"' in warnings[1]


def test_fabric_label_blind_set_is_retried_until_one_succeeds(plug):
    # The once-per-run flag is spent only by a set that returned successfully.
    class OddAndFailing(LabelMatter):
        fail = True

        async def get_fabric_label(self):
            return None

        async def set_default_fabric_label(self, label):
            self.label_calls.append(label)
            if self.fail:
                raise RuntimeError("boom")

    plug.matter = OddAndFailing("HomeAssistant")
    asyncio.run(plug._resync())
    assert plug._fabric_label_blind_set_done is False
    plug.matter.fail = False
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo", "Indigo"]   # failed, retried OK, then not again
    assert plug._fabric_label_blind_set_done is True
    assert plug.device_sync.reconcile_all.call_count == 3


def test_fabric_label_coding_error_in_read_does_not_block_reconcile_and_is_findable(plug):
    class Broken(LabelMatter):
        async def get_fabric_label(self):
            raise AttributeError("no such attribute")

    plug.matter = Broken("HomeAssistant")
    asyncio.run(plug._resync())
    plug.device_sync.reconcile_all.assert_called_once()
    assert plug.matter.label_calls == []
    calls = [c for c in plug.logger.debug.call_args_list if "AttributeError" in str(c)]
    assert calls and calls[0].kwargs.get("exc_info") is True


def test_fabric_label_set_failure_debug_carries_type_and_exc_info(plug):
    class BadSet(LabelMatter):
        async def set_default_fabric_label(self, label):
            raise ValueError("bad")

    plug.matter = BadSet("HomeAssistant")
    asyncio.run(plug._resync())
    calls = [c for c in plug.logger.debug.call_args_list if "could not set fabric label" in str(c)]
    assert calls and calls[0].kwargs.get("exc_info") is True and "ValueError" in str(calls[0])


def test_fabric_label_state_fixture_matches_what_init_creates(plug, plugin_mod):
    # The plug fixture bypasses __init__ and sets the label state by hand; this fails when
    # __init__ gains, loses or renames one of those attributes and the fixture is not updated.
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(plugin_mod.Plugin.__init__)))
    assigned = {node.attr for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
                and isinstance(node.value, ast.Name) and node.value.id == "self"
                and node.attr.startswith("_fabric_label")}
    assert assigned and assigned == {k for k in vars(plug) if k.startswith("_fabric_label")}


def test_fabric_label_unknown_command_falls_back_to_old_behaviour(plug):
    # InvalidCommand (9): a matter-server that does not know get_fabric_label.
    from protocol import ProtocolError

    class OldMatter(LabelMatter):
        async def get_fabric_label(self):
            raise ProtocolError(9, "Unknown command: get_fabric_label")

    plug.matter = OldMatter("HomeAssistant")
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo", "Indigo"]        # old behaviour: set each connect
    assert [t for t in _info_texts(plug) if "fabric label" in t] == []   # cannot claim success
    assert _label_warnings(plug) == []
    assert any("could not be verified" in str(c) for c in plug.logger.debug.call_args_list)
    plug.device_sync.reconcile_all.assert_called()


def test_fabric_label_unknown_command_code_as_string_still_matches(plug):
    from protocol import ProtocolError

    class OldMatter(LabelMatter):
        async def get_fabric_label(self):
            raise ProtocolError("9", "Unknown command")

    plug.matter = OldMatter("HomeAssistant")
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]


@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), ConnectionError("lost"), RuntimeError("boom"),
                                 __import__("protocol").ProtocolError(0, "UnknownError")])
def test_fabric_label_other_read_failure_sends_nothing_and_never_blocks_reconcile(plug, exc):
    # A transient failure is NOT "unknown command": we cannot tell whether the label
    # differs, so we send nothing (no per-node UpdateFabricLabel storm) and say so at debug.
    class FlakyMatter(LabelMatter):
        async def get_fabric_label(self):
            raise exc

    plug.matter = FlakyMatter("HomeAssistant")
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == []
    plug.device_sync.reconcile_all.assert_called_once()
    plug.logger.debug.assert_called()
    assert _label_warnings(plug) == []


@pytest.mark.parametrize("result", [None, "Indigo", ["Indigo"], {}, {"fabric_label": None}, {"fabric_label": 7},
                                    {"other": "Indigo"}])
def test_fabric_label_malformed_read_sets_once_per_run_and_never_claims_success(plug, result):
    class OddMatter(LabelMatter):
        async def get_fabric_label(self):
            return result

    plug.matter = OddMatter("HomeAssistant")
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]                  # once per run, not per connect
    assert [t for t in _info_texts(plug) if "fabric label" in t] == []
    assert _label_warnings(plug) == []
    plug.device_sync.reconcile_all.assert_called()


def test_fabric_label_set_failure_does_not_block_reconcile(plug):
    # Cosmetic op: log at debug, never block the reconcile that makes devices work.
    class BadSet(LabelMatter):
        async def set_default_fabric_label(self, label):
            raise RuntimeError("boom")

    plug.matter = BadSet("HomeAssistant")
    asyncio.run(plug._resync())
    plug.device_sync.reconcile_all.assert_called_once()
    plug.logger.debug.assert_called()
    assert [t for t in _info_texts(plug) if "fabric label" in t] == []


def test_fabric_label_readback_failure_after_set_does_not_claim_success(plug):
    class NoReadBack(LabelMatter):
        async def get_fabric_label(self):
            self.get_calls += 1
            if self.get_calls > 1:
                raise ConnectionError("lost")
            return {"fabric_label": self.label}

    plug.matter = NoReadBack("HomeAssistant")
    asyncio.run(plug._resync())
    assert plug.matter.label_calls == ["Indigo"]
    assert [t for t in _info_texts(plug) if "fabric label" in t] == []
    plug.device_sync.reconcile_all.assert_called_once()


# ---------------------------------------------------------------------------
# Install/update matter-server menu action (pins node so run == install)
# ---------------------------------------------------------------------------

def test_install_handler_pins_node_and_reinstalls(plug, plugin_mod, monkeypatch):
    plug.server_process = SimpleNamespace(install=lambda: True,
                                          resolved_bin_dir="/opt/homebrew/bin")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    plug._restart_expected_until = 0.0
    reinstalled = SimpleNamespace(ensure_installed=Mock(), restart=Mock())
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: reinstalled)
    plug._install_matter_server()
    # the node used for install is pinned so the LaunchAgent runs the same one
    assert plug.pluginPrefs["nodeBinDir"] == "/opt/homebrew/bin"
    assert plug.server_process is reinstalled
    reinstalled.ensure_installed.assert_called_once()
    reinstalled.restart.assert_called_once()                   # auto-restart onto new version
    assert plug._restart_expected_until > 0                    # crash-diagnostic suppressed
    plugin_mod.indigo.server.savePluginPrefs.assert_called()   # pin PERSISTS
    plug.logger.exception.assert_not_called()


def test_install_handler_aborts_and_logs_when_install_fails(plug, plugin_mod, monkeypatch):
    plug.server_process = SimpleNamespace(install=lambda: False, resolved_bin_dir="/x")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    reinstalled = SimpleNamespace(ensure_installed=Mock())
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: reinstalled)
    plug._install_matter_server()
    assert "nodeBinDir" not in plug.pluginPrefs        # no pin on failure
    reinstalled.ensure_installed.assert_not_called()   # no reinstall on failure
    plug.logger.error.assert_called()                  # failure is surfaced, not silent


def test_install_handler_skips_state_mutation_when_stopping(plug, plugin_mod, monkeypatch):
    plug.server_process = SimpleNamespace(install=lambda: True, resolved_bin_dir="/x")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = True                              # plugin tearing down
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess",
                        lambda *a, **k: SimpleNamespace(ensure_installed=Mock()))
    plug._install_matter_server()
    assert "nodeBinDir" not in plug.pluginPrefs        # no pin/rewrite against teardown


def test_menu_install_spawns_daemon_thread_in_local_mode(plug, plugin_mod, monkeypatch):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._install_thread = None
    captured = {}

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            captured.update(target=target, daemon=daemon)

        def start(self):
            captured["started"] = True

        def is_alive(self):
            return False

    monkeypatch.setattr(plugin_mod.threading, "Thread", FakeThread)
    plug.menuInstallMatterServer()
    assert captured.get("started") is True
    assert captured["daemon"] is True
    assert captured["target"] == plug._install_matter_server


def test_menu_install_refuses_when_already_running(plug):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._install_thread = SimpleNamespace(is_alive=lambda: True)
    plug.menuInstallMatterServer()
    plug.logger.warning.assert_called()               # "already in progress", no 2nd install


# ---------------------------------------------------------------------------
# Clean reinstall menu action ("blow away matter-server.js and start fresh")
# ---------------------------------------------------------------------------

def test_install_handler_clean_removes_package_before_reinstall(plug, plugin_mod, monkeypatch):
    order = []
    plug.server_process = SimpleNamespace(
        remove_package=lambda: (order.append("remove"), True)[1],
        install=lambda: (order.append("install"), True)[1],
        resolved_bin_dir="/opt/homebrew/bin")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    plug._restart_expected_until = 0.0
    reinstalled = SimpleNamespace(ensure_installed=Mock(), restart=Mock(return_value=True))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: reinstalled)
    plug._install_matter_server(clean=True)
    assert order == ["remove", "install"]             # package deleted BEFORE reinstalling
    reinstalled.restart.assert_called_once()


def test_a_clean_reinstall_that_could_not_remove_does_not_install_over_it(plug, plugin_mod,
                                                                          monkeypatch):
    """⊗ `remove_package` used to log "Removed the … package" whatever happened.

    npm missing, npm refusing, an OSError starting it and an rmtree that raised
    were all reported as a completed removal — so a clean reinstall quietly
    became a plain reinstall on top of the wedge the user came here to clear,
    and said it had cleared it.
    """
    installed = []
    plug.server_process = SimpleNamespace(
        remove_package=lambda: False,
        install=lambda: installed.append(True) or True,
        resolved_bin_dir="/x")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    plug._restart_expected_until = 0.0
    plug._install_matter_server(clean=True)
    assert installed == []
    said = " ".join(str(c.args[0]) for c in plug.logger.error.call_args_list)
    assert "ABANDONED" in said


def test_install_handler_default_does_not_remove_package(plug, plugin_mod, monkeypatch):
    removed = []
    plug.server_process = SimpleNamespace(
        remove_package=lambda: removed.append(True),
        install=lambda: True, resolved_bin_dir="/x")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    plug._restart_expected_until = 0.0
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess",
                        lambda *a, **k: SimpleNamespace(ensure_installed=Mock(),
                                                        restart=Mock(return_value=True)))
    plug._install_matter_server()                     # clean defaults to False
    assert removed == []                              # a plain update never deletes the package


def test_menu_reinstall_clean_requires_confirmation(plug):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    ok, _vd, errors = plug.menuReinstallMatterServerClean({"confirm": False}, "reinstallMatterServerClean")
    assert ok is False
    assert "confirm" in errors                        # dialog stays open, no destructive action


def test_menu_reinstall_clean_refuses_remote_mode(plug):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "remote"})
    ok, _vd, errors = plug.menuReinstallMatterServerClean({"confirm": True}, "reinstallMatterServerClean")
    assert ok is False
    assert "confirm" in errors


def test_menu_reinstall_clean_spawns_thread_with_clean_kwarg(plug, plugin_mod, monkeypatch):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._install_thread = None
    captured = {}

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None, kwargs=None):
            captured.update(target=target, daemon=daemon, kwargs=kwargs or {})

        def start(self):
            captured["started"] = True

        def is_alive(self):
            return False

    monkeypatch.setattr(plugin_mod.threading, "Thread", FakeThread)
    result = plug.menuReinstallMatterServerClean({"confirm": True}, "reinstallMatterServerClean")
    assert result[0] is True
    assert captured.get("started") is True
    assert captured["kwargs"] == {"clean": True}       # runs the CLEAN reinstall path
    assert captured["target"] == plug._install_matter_server


def test_menu_install_refuses_in_remote_mode(plug):
    plug.pluginPrefs = _IndigoDict({"serverLocation": "remote"})
    plug._install_thread = None
    plug.menuInstallMatterServer()
    plug.logger.error.assert_called()


# --- restart-suppression window: defer (not drop) the crash diagnostic ---

def test_on_server_unreachable_suppresses_and_rearms_within_window(plug):
    plug.server_process = SimpleNamespace(tail_error_log=Mock(return_value="boom"), project_dir="/x")
    plug.matter = SimpleNamespace(rearm_failure_diagnostic=Mock())
    plug._restart_expected_until = 9e18          # far future = inside the window
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)
    plug.logger.error.assert_not_called()                        # not reported as a crash
    plug.server_process.tail_error_log.assert_not_called()
    plug.matter.rearm_failure_diagnostic.assert_called_once()    # DEFERRED, not dropped


def test_on_server_unreachable_surfaces_crash_outside_window(plug):
    plug.server_process = SimpleNamespace(tail_error_log=Mock(return_value="stack trace"),
                                          preflight=Mock(return_value=None),
                                          describe_fatal_cause=Mock(return_value=None),
                                          project_dir="/x")
    plug.matter = SimpleNamespace(rearm_failure_diagnostic=Mock())
    plug._restart_expected_until = 0.0           # window closed
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)
    plug.logger.error.assert_called()                            # real crash surfaced
    plug.matter.rearm_failure_diagnostic.assert_not_called()


def test_on_server_unreachable_no_server_process_is_noop(plug):
    plug.server_process = None
    plug._on_server_unreachable(2)               # must not raise
    plug.logger.error.assert_not_called()


def _unreachable_rig(plug, tail, dropped_after, preflight=None):
    plug.server_process = SimpleNamespace(tail_error_log=Mock(return_value=tail),
                                          preflight=Mock(return_value=preflight),
                                          describe_fatal_cause=Mock(return_value=None),
                                          project_dir="/x")
    plug.matter = SimpleNamespace(rearm_failure_diagnostic=Mock(), dropped_after=dropped_after)
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False


def _errors(plug):
    return " ".join(str(c) for c in plug.logger.error.call_args_list)


def test_a_server_that_connects_then_drops_gets_its_own_report_with_the_tail(plug):
    _unreachable_rig(plug, "TypeError: boom", dropped_after=0.5)
    plug._on_server_unreachable(3)
    said = _errors(plug)
    assert "keeps dropping the connection within" in said and "TypeError: boom" in said, said
    assert "not responding" not in said and "may not be installed" not in said, said


def test_a_server_that_connects_then_drops_with_an_empty_log_is_not_called_uninstalled(plug):
    _unreachable_rig(plug, "", dropped_after=0.5)
    plug._on_server_unreachable(3)
    said = _errors(plug)
    assert "keeps dropping the connection within" in said, said
    assert "may not be installed" not in said and "Install/update" not in said, said


def test_a_refused_server_with_a_tail_keeps_the_crashing_text(plug):
    _unreachable_rig(plug, "stack trace", dropped_after=None)
    plug._on_server_unreachable(3)
    assert "appears to be crashing" in _errors(plug)


def test_a_refused_server_with_an_empty_log_keeps_the_not_installed_hint(plug):
    _unreachable_rig(plug, "", dropped_after=None)
    plug._on_server_unreachable(3)
    assert "may not be installed" in _errors(plug)


_TOO_OLD = "the resolved node (/opt/homebrew/bin/node) is v20.11.1, below the 22.13 that matter-server needs."


@pytest.mark.parametrize("tail", ["stale crash from last week", ""])
def test_a_known_preflight_problem_is_reported_instead_of_crashing_or_not_installed(plug, tail):
    """#270 review: matter-server's own diagnostic must not contradict the refusal. With a
    stale error log it said "appears to be crashing" over old lines; with none, "may not
    be installed ... Install/update" — both wrong when preflight already knows why."""
    _unreachable_rig(plug, tail, dropped_after=None, preflight=_TOO_OLD)
    plug._on_server_unreachable(3)
    said = _errors(plug)
    assert "matter-server cannot start" in said and "v20.11.1" in said and "22.13" in said, said
    assert "appears to be crashing" not in said and "may not be installed" not in said, said
    assert "stale crash" not in said, said
    plug.server_process.preflight.assert_called_once_with(probe=False)   # never a subprocess on the loop


def test_a_server_that_connected_and_dropped_is_not_told_it_cannot_start(plug):
    """It demonstrably started, so the 'cannot start' reason would be false."""
    _unreachable_rig(plug, "TypeError: boom", dropped_after=0.5, preflight=_TOO_OLD)
    plug._on_server_unreachable(3)
    said = _errors(plug)
    assert "keeps dropping the connection" in said and "cannot start" not in said, said


# ---------------------------------------------------------------------------
# Storage-lock diagnosis (no self-heal — see plugin.py's _on_server_unreachable
# docstring for why a mid-run heal was considered and deliberately not shipped;
# #354's sweep at every plugin start already covers the case that matters).
# ---------------------------------------------------------------------------

def _fake_server_process(*, tail, fatal_cause):
    return SimpleNamespace(
        tail_error_log=Mock(return_value=tail),
        preflight=Mock(return_value=None),
        describe_fatal_cause=Mock(return_value=fatal_cause),
        project_dir="/x",
    )


_REAL_CAUSE_NOW = 2000000000.0


def _ts(epoch: float) -> str:
    """matter-server's own log-line timestamp prefix, e.g. "2026-09-15 22:33:33.635"."""
    dt = datetime.fromtimestamp(epoch)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _write_matter_pid(storage_path: str, pid: int) -> None:
    os.makedirs(storage_path, exist_ok=True)
    with open(os.path.join(storage_path, "matter.pid"), "w", encoding="utf-8") as handle:
        handle.write(f"{pid} deadbeef\n")


def _real_storage_lock_cause(tail: str, ps_stdout: str, storage_path: str, ps_returncode: int = 0,
                             raise_oserror: bool = False):
    """Classify ``tail`` through the REAL LaunchAgent.describe_fatal_cause(), with
    a fake ``ps`` seam — exercises the actual pid-parsing/description logic
    rather than restating it, then hands the resulting :class:`FatalCause` to a
    fake ``ServerProcess`` for a plugin-level test. The fake agent is given a
    bootstrap wall time via ``now`` so the freshness gate does not swallow
    ``tail``'s timestamp (see :func:`_ts` — callers must prefix their FATAL line
    with one, dated at or after ``_REAL_CAUSE_NOW - 1``)."""
    import launch_agent

    def _runner(cmd, **kw):  # noqa: ANN001
        if raise_oserror:
            raise OSError(2, "No such file or directory: 'ps'")
        return SimpleNamespace(returncode=ps_returncode, stdout=ps_stdout)

    agent = launch_agent.LaunchAgent(
        launch_agent.AgentSpec(label="l", package="matter-server", install_spec="matter-server@1",
                               default_entry="e", storage_path=storage_path, out_log="o.log",
                               err_log="e.log", argv=lambda a: []),
        {}, Mock(),
        runner=_runner,
        now=lambda: _REAL_CAUSE_NOW,
    )
    agent._bootstrap_wall_time = _REAL_CAUSE_NOW - 1  # "just bootstrapped" — the tail is fresh
    monkeypatch_tail = lambda max_lines=200: tail  # noqa: E731
    agent.tail_error_log = monkeypatch_tail
    return agent.describe_fatal_cause()


def test_on_server_unreachable_storage_lock_names_pid_and_process_no_reboot_no_eaddrinuse(
        plug, tmp_path):
    storage = str(tmp_path / "store")
    _write_matter_pid(storage, 607)
    tail = (f"{_ts(_REAL_CAUSE_NOW - 1)} FATAL MatterServer Server failed to start "
            f"[storage-lock] Storage is locked by another process (pid 607)")
    cause = _real_storage_lock_cause(
        tail, "/System/Library/PrivateFrameworks/AssetCache.framework/Support/"
              "AssetCacheManagerService\n", storage)
    assert cause is not None and cause.kind == "storage-lock"
    sp = _fake_server_process(tail=tail, fatal_cause=cause)
    plug.server_process = sp
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)
    said = str(plug.logger.error.call_args_list[0])
    assert "607" in said
    assert "AssetCacheManagerService" in said
    assert "Restart the Matter controller" in said
    assert "reboot" not in said.lower()
    assert "EADDRINUSE" not in said


def test_on_server_unreachable_ps_failure_says_could_not_identify_not_a_guess(plug, tmp_path):
    storage = str(tmp_path / "store")
    _write_matter_pid(storage, 607)
    tail = (f"{_ts(_REAL_CAUSE_NOW - 1)} FATAL Server failed to start [storage-lock] "
            f"Storage is locked by another process (pid 607)")
    cause = _real_storage_lock_cause(tail, "", storage, raise_oserror=True)       # ps could not run
    assert cause is not None and cause.kind == "storage-lock"
    assert "could not be identified" in cause.message
    sp = _fake_server_process(tail=tail, fatal_cause=cause)
    plug.server_process = sp
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)
    said = str(plug.logger.error.call_args_list[0])
    assert "could not be identified" in said
    # must not have crashed getting here, and must not fabricate a description
    assert "AssetCache" not in said


def test_on_server_unreachable_port_conflict_cause_carries_no_storage_lock_hint(plug):
    from launch_agent import FatalCause
    sp = _fake_server_process(
        tail="FATAL Server failed to start: listen EADDRINUSE 127.0.0.1:5580",
        fatal_cause=FatalCause("port-conflict", "FATAL … EADDRINUSE …"),
    )
    plug.server_process = sp
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)                     # must not raise
    said = str(plug.logger.error.call_args_list[0])
    assert "EADDRINUSE" in said


def test_on_server_unreachable_classifier_raising_still_logs_tail_and_warns(plug):
    # This callback runs inside the WS client's run loop: an escape ends reconnection
    # for good, so a broken classifier must degrade to the plain tail, not raise —
    # but a classifier failure is itself worth a WARNING, not silence.
    sp = _fake_server_process(
        tail="FATAL … [storage-lock] Storage is locked by another process (pid 607)",
        fatal_cause=None,
    )
    sp.describe_fatal_cause = Mock(side_effect=RuntimeError("classifier broke"))
    plug.server_process = sp
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug._on_server_unreachable(2)                     # must not raise
    said = str(plug.logger.error.call_args_list[0])
    assert "storage-lock" in said                      # the raw tail still reached the user
    plug.logger.warning.assert_called_once()
    warned = str(plug.logger.warning.call_args_list[0])
    assert "classifier broke" in warned


def test_install_handler_logs_when_restart_fails(plug, plugin_mod, monkeypatch):
    plug.server_process = SimpleNamespace(install=lambda: True, resolved_bin_dir="/x")
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._stopping = False
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    reinstalled = SimpleNamespace(ensure_installed=Mock(), restart=Mock(return_value=False))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: reinstalled)
    plug._install_matter_server()
    plug.logger.error.assert_called()            # restart failure surfaced, not silent success
    assert plug._restart_expected_until == 0.0   # window cleared so the crash diagnostic works


def test_menu_restart_sets_window_on_success(plug, plugin_mod, monkeypatch):
    # ServerProcess MUST be patched: the menu rebuilds it from current prefs, and an
    # unpatched one would construct a real instance against the real $HOME (whose
    # ensure_installed can delete the developer's live LaunchAgent plist).
    rebuilt = SimpleNamespace(ensure_installed=Mock(return_value=False), left_alone_reason=None,
                              restart=Mock(return_value=True))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock(return_value=True))
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = True
    plug.menuRestartMatterServer()
    assert plug._restart_expected_until > 0       # outage treated as expected
    rebuilt.restart.assert_called_once()


def test_menu_restart_refuses_when_the_job_was_left_alone_on_a_too_old_node(plug, plugin_mod, monkeypatch):
    """#270 review: ensure_installed() is False for "left running, so restart it" — but a job
    left alone BECAUSE its node is too old must not be bounced onto that same node."""
    def _boom():
        raise AssertionError("restart() must not run: it would kill a working server")

    rebuilt = SimpleNamespace(
        ensure_installed=Mock(return_value=False), restart=_boom,
        left_alone_reason="the resolved node (/opt/homebrew/bin/node) is v20.11.1, below the 22.13")
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace()
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug.menuRestartMatterServer()
    said = _errors(plug)
    assert "v20.11.1" in said and "NOT restarted" in said and "still running" in said, said
    assert plug._restart_expected_until == 0.0, "no expected-outage window: nothing is going down"


def _restart_rig(plug, plugin_mod, monkeypatch, restart_ok=True):
    rebuilt = SimpleNamespace(ensure_installed=Mock(return_value=False), left_alone_reason=None,
                              restart=Mock(return_value=restart_ok))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock(return_value=restart_ok))
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    coro = Mock()   # a stand-in coroutine: .close() must exist
    plug.matter = SimpleNamespace(halted=True, connected=False, retry_now=Mock(return_value=True),
                                  resume_and_run=Mock(return_value=coro))
    plug.runtime = Mock()
    return coro


def test_menu_restart_resumes_a_halted_matter_connection_through_the_loop(plug, plugin_mod, monkeypatch):
    # #403: nothing used to bring a halted connection back. The menu runs on an Indigo
    # thread and the client on the loop, so it must go through runtime.submit.
    coro = _restart_rig(plug, plugin_mod, monkeypatch)
    plug.menuRestartMatterServer()
    plug.matter.resume_and_run.assert_called_once_with()
    plug.runtime.submit.assert_called_once_with(coro)
    plug.runtime.submit.return_value.add_done_callback.assert_called_once_with(plug._log_run_future)
    plug.matter.retry_now.assert_not_called()
    assert "restart requested — retrying the halted connection" in str(plug.logger.info.call_args_list)


def test_menu_restart_leaves_a_healthy_connection_alone(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.matter.halted, plug.matter.connected = False, True
    plug.matter.resume_and_run = Mock(side_effect=AssertionError("resumed a healthy client"))
    plug.menuRestartMatterServer()
    plug.runtime.submit.assert_not_called()
    plug.matter.retry_now.assert_not_called()   # a poke on a live connection would skip a later backoff


def test_a_failed_menu_restart_does_not_resume(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch, restart_ok=False)
    plug.matter.resume_and_run = Mock(side_effect=AssertionError("resumed after a failed restart"))
    plug.menuRestartMatterServer()
    plug.runtime.submit.assert_not_called()


def test_a_stopped_runtime_costs_a_warning_not_the_menu(plug, plugin_mod, monkeypatch):
    coro = _restart_rig(plug, plugin_mod, monkeypatch)
    plug.runtime.submit = Mock(side_effect=RuntimeError("asyncio runtime is not running"))
    plug.menuRestartMatterServer()                     # must not raise into Indigo
    assert "reload the plugin" in str(plug.logger.warning.call_args_list)
    coro.close.assert_called_once_with()               # else "coroutine was never awaited"


def test_menu_restart_pokes_a_retrying_not_halted_client(plug, plugin_mod, monkeypatch):
    # A crash-looping server grows the wait to 30 s; after the user restarts it the
    # client must not sleep out the rest of it silently.
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.matter.halted = False
    plug.runtime.submit = Mock(side_effect=AssertionError("submitted for a client that is not halted"))
    plug.menuRestartMatterServer()
    plug.matter.retry_now.assert_called_once_with()
    plug.matter.resume_and_run.assert_not_called()
    assert "cut the reconnect wait short" in str(plug.logger.debug.call_args_list)


def test_the_poke_does_not_touch_the_expected_restart_window(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.matter.halted = False
    plug._retry_matter_connection()
    assert plug._restart_expected_until == 0.0   # neither armed nor cleared by the retry itself


def test_a_halted_flag_that_is_not_a_real_bool_is_not_a_halt(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.matter = Mock(connected=False)            # .halted is a truthy Mock
    plug._retry_matter_connection()
    plug.runtime.submit.assert_not_called()
    plug.matter.resume_and_run.assert_not_called()


def test_a_failed_retry_cannot_become_a_failed_menu_restart(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.matter.resume_and_run = Mock(side_effect=ValueError("boom"))
    plug.menuRestartMatterServer()                     # must not raise
    assert "reload the plugin" in str(plug.logger.warning.call_args_list)


def test_menu_restart_resumes_when_ensure_installed_already_reloaded(plug, plugin_mod, monkeypatch):
    # the `reloaded is True` branch: launchd was reloaded, restart() is NOT called again
    coro = _restart_rig(plug, plugin_mod, monkeypatch)
    rebuilt = SimpleNamespace(ensure_installed=Mock(return_value=True),
                              restart=Mock(side_effect=AssertionError("restarted twice")))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.menuRestartMatterServer()
    plug.runtime.submit.assert_called_once_with(coro)


def test_install_resumes_a_halted_matter_connection(plug, plugin_mod, monkeypatch):
    coro = _restart_rig(plug, plugin_mod, monkeypatch)
    plug.server_process = SimpleNamespace(install=lambda: True, resolved_bin_dir="/x")
    plug._stopping = False
    plug._install_matter_server()
    plug.runtime.submit.assert_called_once_with(coro)
    plug.runtime.submit.return_value.add_done_callback.assert_called_once_with(plug._log_run_future)


def test_a_failed_retry_after_install_is_not_reported_as_an_install_failure(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch)
    plug.server_process = SimpleNamespace(install=lambda: True, resolved_bin_dir="/x")
    plug._stopping = False
    plug.matter.resume_and_run = Mock(side_effect=ValueError("boom"))
    plug._install_matter_server()
    errors = str(plug.logger.error.call_args_list) + str(plug.logger.exception.call_args_list)
    assert "did not complete" not in errors and "not pinned" not in errors, errors
    assert "reload the plugin" in str(plug.logger.warning.call_args_list)


def test_a_failed_install_restart_does_not_resume(plug, plugin_mod, monkeypatch):
    _restart_rig(plug, plugin_mod, monkeypatch, restart_ok=False)
    plug.server_process = SimpleNamespace(install=lambda: True, resolved_bin_dir="/x")
    plug._stopping = False
    plug._install_matter_server()
    plug.runtime.submit.assert_not_called()


def test_menu_restart_clears_window_on_failure(plug, plugin_mod, monkeypatch):
    rebuilt = SimpleNamespace(ensure_installed=Mock(return_value=False), left_alone_reason=None,
                              restart=Mock(return_value=False))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock(return_value=False))
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug.menuRestartMatterServer()
    assert plug._restart_expected_until == 0.0    # failed restart must not suppress diagnostics
    plug.logger.error.assert_called()


def test_menu_restart_applies_prefs_changed_since_startup(plug, plugin_mod, monkeypatch):
    # The bug this guards: ServerProcess snapshots prefs at construction and restart()
    # bootstraps the plist as it is on disk, so without a rebuild + ensure_installed a
    # security-relevant setting changed since startup is silently NOT applied while the
    # menu still reports success. Seen in the field with enableTestNetDcl.
    seen = {}
    # ONE parent mock so the call SEQUENCE is recorded. Independent Mocks would let
    # ensure_installed run *after* restart() — which reintroduces the exact bug, since
    # restart() bootstraps whatever is on disk at the time — with the suite still green.
    parent = Mock()
    parent.ensure_installed.return_value = False   # job left running, so restart() must run
    parent.restart.return_value = True
    rebuilt = SimpleNamespace(ensure_installed=parent.ensure_installed, restart=parent.restart,
                              left_alone_reason=None)

    def _factory(prefs, logger):
        seen.update(prefs)
        return rebuilt

    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", _factory)
    stale = SimpleNamespace(restart=Mock(return_value=True))
    plug.server_process = stale
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local", "enableTestNetDcl": True})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug.menuRestartMatterServer()
    assert seen["enableTestNetDcl"] is True       # current prefs reached the new instance
    assert [c[0] for c in parent.mock_calls] == ["ensure_installed", "restart"]
    stale.restart.assert_not_called()             # never restart the stale snapshot


def test_menu_restart_does_not_double_restart_when_prefs_changed(plug, plugin_mod, monkeypatch):
    # ensure_installed() returning True means it ALREADY reloaded launchd for the new
    # plist. Restarting again would stop and start the server a second time — two
    # outages, every device's session dropped twice — in exactly the case this menu
    # exists for.
    parent = Mock()
    parent.ensure_installed.return_value = True
    rebuilt = SimpleNamespace(ensure_installed=parent.ensure_installed, restart=parent.restart,
                              left_alone_reason=None)
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock())  # non-None: management is on
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug.menuRestartMatterServer()
    parent.restart.assert_not_called()
    plug.logger.info.assert_called()              # still reported as a restart to the user


def test_menu_restart_stops_when_preflight_tore_the_plist_down(plug, plugin_mod, monkeypatch):
    # ensure_installed() returning None means preflight failed and the LaunchAgent was
    # REMOVED. restart() would then bootstrap a missing file and report the wrong cause,
    # so the menu must stop and say what actually happened.
    parent = Mock()
    parent.ensure_installed.return_value = None
    rebuilt = SimpleNamespace(ensure_installed=parent.ensure_installed, restart=parent.restart,
                              left_alone_reason=None)
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock())  # non-None: management is on
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug.menuRestartMatterServer()
    parent.restart.assert_not_called()
    assert plug._restart_expected_until == 0.0    # no outage to suppress; diagnostics stay live
    plug.logger.error.assert_called()


def test_menu_restart_clears_window_when_ensure_installed_raises(plug, plugin_mod, monkeypatch):
    # _expect_restart() arms a 30s window BEFORE ensure_installed() runs. If that throws
    # (permissions, full disk) the window must not be left armed, or the crash diagnostic
    # is suppressed for 30s while the server is down.
    rebuilt = SimpleNamespace(ensure_installed=Mock(side_effect=OSError("boom")),
                              restart=Mock(return_value=True))
    monkeypatch.setattr(plugin_mod.matter_server_menu_mixin, "ServerProcess", lambda *a, **k: rebuilt)
    plug.server_process = SimpleNamespace(restart=Mock())  # non-None: management is on
    plug.pluginPrefs = _IndigoDict({"serverLocation": "local"})
    plug._restart_expected_until = 0.0
    plug._restart_notice_shown = False
    plug.menuRestartMatterServer()                 # must not raise into Indigo's dispatcher
    assert plug._restart_expected_until == 0.0
    plug.logger.exception.assert_called()


# ---------------------------------------------------------------------------
# #182 — the periodic port-conflict check (review finding: _apply alone leaves
# a multi-day blind spot, because launchd respawns matter-server on its own and
# the WS client reports "connected" while talking to the wrong server)
# ---------------------------------------------------------------------------

def _fake_agent(port, package, report, *, due_bootstrap=None, has_pid=True, verdict=VERDICT_CONFLICT_FREE,
                fatal_cause=None, holds_port=True):
    """A LaunchAgent-shaped fake for one agent's contribution to a tick (#182/#187).

    ``due_bootstrap`` is the deadline TOKEN ``due_for_bootstrap_verification()``
    would hand back — ``None`` means nothing pending (the post-review
    ``Optional[float]`` contract; it used to be a bare bool, and a caller wanting
    "due" now passes a real ``time.monotonic()`` value, not ``True``). ``report``,
    ``verdict`` and ``has_pid`` may be a plain value or a zero-arg callable,
    mirroring the existing mutable-state-dict pattern used below. ``fatal_cause``
    defaults to None (no FATAL line) — only the VERDICT_DEAD branch reads it.
    """
    return SimpleNamespace(
        port_conflict_report=lambda: report() if callable(report) else report,
        spec=SimpleNamespace(port=port, package=package, err_log=f"{package}.err.log"),
        log_dir="/tmp/fake-log-dir",
        due_for_bootstrap_verification=lambda: due_bootstrap() if callable(due_bootstrap) else due_bootstrap,
        clear_bootstrap_verification=lambda observed: None,
        post_bootstrap_verdict=lambda: verdict() if callable(verdict) else verdict,
        managed_job_has_pid=lambda: has_pid() if callable(has_pid) else has_pid,
        describe_fatal_cause=lambda: fatal_cause() if callable(fatal_cause) else fatal_cause,
        managed_pid_holds_port=lambda: holds_port() if callable(holds_port) else holds_port,
    )


def _plug_with_server(plug, report, *, due_bootstrap=None):
    plug.server_process = _fake_agent(5580, "matter-server", report, due_bootstrap=due_bootstrap)
    return plug


def _plug_with_bridge(plug, report, *, due_bootstrap=None):
    plug.bridge_process = _fake_agent(5581, "indigo-matter-bridge", report,
                                      due_bootstrap=due_bootstrap)
    return plug


def test_port_conflict_tick_reports_a_conflict(plug):
    _plug_with_server(plug, "port 5580 is held by pid 659")
    plug._port_conflict_tick()
    assert "659" in " ".join(str(c) for c in plug.logger.error.call_args_list)


def test_port_conflict_tick_is_silent_when_all_is_well(plug):
    _plug_with_server(plug, None)
    plug._port_conflict_tick()
    assert not plug.logger.error.called


def test_a_standing_conflict_is_logged_once_not_every_pass(plug):
    _plug_with_server(plug, "port 5580 is held by pid 659")
    for _ in range(5):
        plug._next_port_check = 0.0          # force the interval open each time
        plug._port_conflict_tick()
    assert plug.logger.error.call_count == 1  # 240/hour would bury the log


def test_a_resolved_conflict_is_announced_then_stays_quiet(plug):
    state = {"report": "port 5580 is held by pid 659"}
    _plug_with_server(plug, lambda: state["report"])
    plug._port_conflict_tick()
    state["report"] = None
    plug._next_port_check = 0.0
    plug._port_conflict_tick()
    assert "resolved" in " ".join(str(c) for c in plug.logger.info.call_args_list)
    plug.logger.info.reset_mock()
    plug._next_port_check = 0.0
    plug._port_conflict_tick()
    assert not plug.logger.info.called


def test_port_conflict_tick_respects_its_slow_interval(plug):
    calls = {"n": 0}

    def report():
        calls["n"] += 1
        return None
    _plug_with_server(plug, report)
    plug._port_conflict_tick()               # runs (interval starts at 0.0)
    plug._port_conflict_tick()               # suppressed — shells out to lsof/ps
    assert calls["n"] == 1


def test_port_conflict_tick_is_skipped_for_a_remote_matter_server(plug):
    plug.server_process = None               # remote: not ours to police
    plug._port_conflict_tick()
    assert not plug.logger.error.called


def test_a_failing_port_check_never_kills_the_watchdog(plug):
    def boom():
        raise OSError("ps exploded")
    _plug_with_server(plug, boom)
    plug._port_conflict_tick()               # must not raise
    assert not plug.logger.error.called      # a diagnostic failure is not a conflict


# ---------------------------------------------------------------------------
# #187 — the bridge agent is polled too, and a pending post-bootstrap
# verification runs even inside the slow interval
# ---------------------------------------------------------------------------

def test_port_conflict_tick_also_polices_the_bridge_agent(plug):
    """Before #187 only server_process was ever checked; bridge_process was
    read via getattr and, being absent/None, silently skipped forever."""
    _plug_with_bridge(plug, "port 5581 is held by pid 777")
    plug._port_conflict_tick()
    assert "777" in " ".join(str(c) for c in plug.logger.error.call_args_list)


def test_port_conflict_tick_polices_both_agents_independently(plug):
    _plug_with_server(plug, "port 5580 is held by pid 659")
    _plug_with_bridge(plug, None)
    plug._port_conflict_tick()
    messages = " ".join(str(c) for c in plug.logger.error.call_args_list)
    assert "659" in messages and "5581" not in messages


def test_port_conflict_tick_is_skipped_when_bridge_agent_never_started(plug):
    plug.bridge_process = None               # XG5: nothing exported this session
    plug._port_conflict_tick()
    assert not plug.logger.error.called


def test_bridge_port_conflict_uses_its_own_last_seen_state(plug):
    """A newly-resolved bridge conflict must be announced even though the
    controller's conflict is still standing (or vice versa) — proving the two
    keep independent last-logged verdicts rather than sharing one."""
    _plug_with_server(plug, "port 5580 is held by pid 659")           # standing controller conflict
    bridge_state = {"report": "port 5581 is held by pid 777"}
    plug.bridge_process = _fake_agent(5581, "indigo-matter-bridge",
                                      lambda: bridge_state["report"])
    plug._port_conflict_tick()
    assert plug.logger.error.call_count == 2   # both conflicts are new
    plug.logger.error.reset_mock()
    bridge_state["report"] = None              # only the bridge conflict resolves
    plug._next_port_check = 0.0
    plug._next_bridge_port_check = 0.0
    plug._port_conflict_tick()
    assert not plug.logger.error.called        # controller conflict unchanged → not re-logged
    assert "resolved" in " ".join(str(c) for c in plug.logger.info.call_args_list)


def test_a_bootstrap_pending_verification_runs_inside_the_slow_interval(plug):
    """The whole point of #187: a fresh bootstrap's port must be re-checked once
    its bind window has passed, not whenever the 300s cadence next happens to
    land — so a due verification must bypass the interval gate."""
    calls = {"n": 0}

    def report():
        calls["n"] += 1
        return None
    _plug_with_server(plug, report, due_bootstrap=time.monotonic())
    plug._next_port_check = time.monotonic() + 10_000  # deep inside the interval
    plug._port_conflict_tick()
    assert calls["n"] == 1


def test_a_bootstrap_pending_verification_is_consumed_once_checked(plug):
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=time.monotonic())
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    agent.clear_bootstrap_verification.assert_called_once()


# ---------------------------------------------------------------------------
# #187 review — the redesign: clear only on a rendered verdict, retry while
# too young to tell, and disarm loudly (not silently) on a hard timeout.
# ---------------------------------------------------------------------------

def test_a_raising_report_leaves_the_flag_armed_for_a_retry(plug):
    """The retry itself: a report that keeps raising must not be treated as a
    verdict, and a LATER tick must still be able to probe again — proving a
    natural `finally:` refactor (clear unconditionally) is NOT what runs."""
    now = time.monotonic()
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise OSError("ps exploded")

    agent = _fake_agent(5580, "matter-server", boom, due_bootstrap=now)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._next_port_check = time.monotonic() + 10_000  # only the due-bypass lets this run at all
    plug._port_conflict_tick()
    agent.clear_bootstrap_verification.assert_not_called()
    assert calls["n"] == 1
    plug._port_conflict_tick()                          # a later tick retries
    assert calls["n"] == 2


def test_due_bootstrap_with_a_real_conflict_uses_the_existing_error_path_and_clears(plug):
    """The actual jarvis incident, composed end to end: a due verification whose
    report is a real conflict string is logged through the ordinary error path
    (not a second, duplicate log) and the verification is cleared."""
    now = time.monotonic()
    agent = _fake_agent(5580, "matter-server", "port 5580 is held by pid 659", due_bootstrap=now)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    assert plug.logger.error.call_count == 1
    assert "659" in str(plug.logger.error.call_args_list[0])
    agent.clear_bootstrap_verification.assert_called_once_with(now)


def test_due_bootstrap_with_no_pid_is_reported_as_the_187_fault_and_cleared(plug):
    """None + no pid is the #187 fault itself (bootstrap OK, process then lost
    the bind race and exited) — distinct from every other None case, and the
    one the old "clear on any non-raising call" code swallowed silently.
    ``fatal_cause`` defaults to None here (no FATAL line to classify), so the
    message must say the cause is unknown rather than guess a bind race."""
    now = time.monotonic()
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=now,
                        verdict=VERDICT_DEAD, has_pid=False)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    assert plug.logger.error.call_count == 1
    said = str(plug.logger.error.call_args_list[0])
    assert "matter-server" in said
    assert "unknown" in said
    assert "EADDRINUSE" not in said
    agent.clear_bootstrap_verification.assert_called_once_with(now)


def test_due_bootstrap_dead_with_storage_lock_cause_omits_eaddrinuse(plug):
    """A classified storage-lock cause must be used verbatim — never overridden
    by the old hard-coded EADDRINUSE/bind-race guess."""
    now = time.monotonic()
    from launch_agent import FatalCause
    cause = FatalCause("storage-lock", "pid 607 (AssetCache) holds the storage lock…")
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=now,
                        verdict=VERDICT_DEAD, has_pid=False, fatal_cause=cause)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    said = str(plug.logger.error.call_args_list[0])
    assert "pid 607" in said and "AssetCache" in said
    assert "EADDRINUSE" not in said
    assert "bind race" not in said


def test_due_bootstrap_dead_with_eaddrinuse_cause_keeps_bind_race_wording(plug):
    """The bind-race wording is now EARNED by an actual EADDRINUSE hit, not assumed."""
    now = time.monotonic()
    from launch_agent import FatalCause
    cause = FatalCause("port-conflict", "FATAL … listen EADDRINUSE 127.0.0.1:5580")
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=now,
                        verdict=VERDICT_DEAD, has_pid=False, fatal_cause=cause)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    said = str(plug.logger.error.call_args_list[0])
    assert "EADDRINUSE" in said
    assert "bind race" in said


def test_due_bootstrap_dead_message_never_doubles_the_final_period(plug):
    """The template appends ". See <path>." after the cause text — a storage-lock
    cause's own message always ends in a sentence (its remedy), so naively
    concatenating the two used to print "...to clear it.. See ...", a literal
    double period. The log call's args are %-formatted here exactly as real
    logging would lazily do it — a Mock logger never performs that interpolation
    on its own, so a plain ``str(call_args)`` (as sibling tests here use for a
    simple substring check) can't see an artifact that only appears AT the seam
    between two args. Mutation check: remove the ``.rstrip(".")`` in
    ``_dead_verdict_cause_text`` and this test fails."""
    now = time.monotonic()
    from launch_agent import FatalCause
    cause = FatalCause(
        "storage-lock",
        "pid 607 (AssetCache) holds the storage lock and looks like this plugin's "
        "own matter-server process. Use Plugins ▸ Matter ▸ Restart the Matter "
        "controller to clear it.",
    )
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=now,
                        verdict=VERDICT_DEAD, has_pid=False, fatal_cause=cause)
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    fmt, *args = plug.logger.error.call_args_list[0].args
    formatted = fmt % tuple(args)
    assert ".." not in formatted


def test_due_bootstrap_pending_leaves_the_flag_armed_then_clears_once_settled(plug):
    """None + a young pid is NOT a verdict — retried, not cleared — until the
    process ages past the grace window, at which point the next tick clears it."""
    now = time.monotonic()
    state = {"verdict": VERDICT_PENDING}
    agent = _fake_agent(5580, "matter-server", None, due_bootstrap=now,
                        verdict=lambda: state["verdict"])
    agent.clear_bootstrap_verification = Mock()
    plug.server_process = agent
    plug._port_conflict_tick()
    agent.clear_bootstrap_verification.assert_not_called()
    state["verdict"] = VERDICT_CONFLICT_FREE
    plug._port_conflict_tick()
    agent.clear_bootstrap_verification.assert_called_once_with(now)


def test_a_verification_stuck_past_the_hard_timeout_is_disarmed_loudly(plug):
    """Bounds the retry churn from a persistently-raising report: past
    2*STARTUP_GRACE_SECONDS since arming, disarm with ONE warning and stop
    probing — rather than retrying every 15s forever."""
    stale_deadline = time.monotonic() - (2 * STARTUP_GRACE_SECONDS + 1)

    class _Agent:
        def __init__(self):
            self.spec = SimpleNamespace(port=5580, package="matter-server")
            self.log_dir = "/tmp/fake-log-dir"
            self._deadline = stale_deadline
            self.report_calls = 0

        def port_conflict_report(self):
            self.report_calls += 1
            return None

        def due_for_bootstrap_verification(self):
            return self._deadline

        def clear_bootstrap_verification(self, observed):
            if self._deadline == observed:
                self._deadline = None

    agent = _Agent()
    plug.server_process = agent
    plug._port_conflict_tick()
    assert agent.report_calls == 0, "abandoned before ever probing"
    assert plug.logger.warning.call_count == 1
    assert agent.due_for_bootstrap_verification() is None
    plug.logger.warning.reset_mock()
    plug._port_conflict_tick()                          # the regular interval now applies
    assert agent.report_calls == 0, "no further probes on the next tick"
    assert not plug.logger.warning.called


# ---------------------------------------------------------------------------
# Issue #374 — a matter-server 1.6.1 that cannot start exits 1, and launchd
# respawns it about every 10 s. Driven end to end through a REAL ServerProcess
# whose `launchctl print` answers with text captured from a real exit-1 job, on
# a mocked monotonic clock, so every phase of the 10 s cycle the 15 s watchdog
# can land on is exercised.
# ---------------------------------------------------------------------------

def _respawning_controller(tmp_path, monkeypatch, *, alive_for, phase, listen_pids, fatal):
    from test_server_process import ProcRunner, _sp_proc, launchctl_print_fixture
    clock = {"t": 50_000.0}
    start = clock["t"]
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    def offset():
        return (clock["t"] - start + phase) % 10

    running = launchctl_print_fixture("respawn_attempt_running")
    between = launchctl_print_fixture("respawn_spawn_scheduled")

    # Controls a test may set on the returned clock dict:
    #   fail_prints / etime_none: the next N `launchctl print` / `ps -o etime=` reads fail.
    #   runs0, epoch: `runs` = runs0 + one per 10 s cycle since epoch (a restart sets 1, now).
    #   bound_at: our attempt (pid 33602) bound the port at this time and stays up.
    clock.update(fail_prints=0, etime_none=0, runs0=3, epoch=start, bound_at=None)

    def text():
        if clock["bound_at"] is not None:            # recovered: one attempt, up and serving
            return running.replace("\truns = 3\n", f"\truns = {clock['bound_runs']}\n", 1)
        # launchd's `runs` climbs once per ~10 s cycle, as it does for a real loop.
        runs = clock["runs0"] + int((clock["t"] - clock["epoch"] + phase) // 10)
        return (running if offset() < alive_for else between).replace(
            "\truns = 3\n", f"\truns = {runs}\n", 1)

    def etime():
        if clock["etime_none"]:
            clock["etime_none"] -= 1
            return None                              # ps: the pid died between the two reads
        age = clock["t"] - clock["bound_at"] if clock["bound_at"] is not None else offset()
        return f"{int(age) // 60:02d}:{int(age) % 60:02d}"
    runner = ProcRunner(print_text=text, proc_etime=etime, listen_pids=listen_pids,
                        ps_lines=[f"{pid} node /elsewhere/MatterServer.js --port 5580" for pid in listen_pids])
    clock["runner"] = runner

    def fatal_if_restarted(cmd, **kwargs):
        # Make-it-fatal: nothing in the watchdog may restart, stop or signal anything.
        if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"]) or cmd[:1] == ["kill"]:
            raise AssertionError(f"the watchdog must only report, never act: {cmd}")
        if cmd[:2] == ["launchctl", "print"] and clock["fail_prints"]:
            clock["fail_prints"] -= 1
            return subprocess.CompletedProcess(cmd, 113, stdout="", stderr="Could not find service")
        return runner(cmd, **kwargs)
    agent = _sp_proc(tmp_path, Mock(), fatal_if_restarted)
    os.makedirs(agent.log_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    with open(os.path.join(agent.log_dir, agent.spec.err_log), "w", encoding="utf-8") as handle:
        handle.write(f"{stamp} FATAL MatterServer Server failed to start {fatal}\n")
    agent._bootstrap_wall_time = time.time() - 1          # as _bootstrap_and_record() sets it
    agent._bootstrap_verify_after = start + STARTUP_GRACE_SECONDS
    return agent, clock


def _texts(method):
    return [c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]) for c in method.call_args_list]


def _ticks(plug, clock, n):
    for _ in range(n):
        plug._port_conflict_tick()
        clock["t"] += 15


_RIVAL_FATAL = "listen EADDRINUSE: address already in use 127.0.0.1:5580"
_LOCK_FATAL = "[storage-lock] Storage is locked by another process (pid 607)"


@pytest.mark.parametrize("failure", ["fail_prints", "etime_none"])
def test_one_unreadable_sample_mid_loop_changes_nothing(plug, tmp_path, monkeypatch, failure):
    """A failed `launchctl print`, or a `ps` age that could not be read (the pid died
    between the two reads), in the middle of a reported loop. It used to wipe the
    baseline: the #182 message naming OUR changing pid, a "resolved" line while the
    rival still held the port, then the loop report again."""
    agent, clock = _respawning_controller(tmp_path, monkeypatch, alive_for=9, phase=4,
                                          listen_pids=[777], fatal=_RIVAL_FATAL)
    plug.server_process, plug.bridge_process = agent, None
    _ticks(plug, clock, 40)
    clock[failure] = 1
    plug._next_port_check = 0.0
    _ticks(plug, clock, 60)
    errors = _texts(plug.logger.error)
    assert len(errors) == 1, errors
    assert not [t for t in errors if "33602" in t]
    assert not [t for t in _texts(plug.logger.info) if "resolved" in t]


def test_a_restart_that_does_not_fix_a_loop_never_says_resolved(plug, tmp_path, monkeypatch):
    """Restart the Matter controller during a storage-lock loop (the remedy the message
    suggests) and the lock is still held: the new job's `runs` starts again at 1. No
    "resolved" may appear; the loop may be reported again at most once (the user
    acted, so one re-report is fair — here it reads the same, so it is not)."""
    agent, clock = _respawning_controller(tmp_path, monkeypatch, alive_for=1, phase=4,
                                          listen_pids=[], fatal=_LOCK_FATAL)
    plug.server_process, plug.bridge_process = agent, None
    _ticks(plug, clock, 40)
    assert len(_texts(plug.logger.error)) == 1
    # What _bootstrap_and_record() does on the menu restart; launchd's count restarts.
    agent._respawn_baseline = None
    agent._bootstrap_verify_after = clock["t"] + STARTUP_GRACE_SECONDS
    clock["runs0"], clock["epoch"] = 1, clock["t"]
    _ticks(plug, clock, 60)
    assert not [t for t in _texts(plug.logger.info) if "resolved" in t]
    assert len(_texts(plug.logger.error)) <= 2


def test_a_loop_that_ends_is_announced_once_and_never_blames_our_own_server(plug, tmp_path, monkeypatch):
    agent, clock = _respawning_controller(tmp_path, monkeypatch, alive_for=9, phase=4,
                                          listen_pids=[777], fatal=_RIVAL_FATAL)
    plug.server_process, plug.bridge_process = agent, None
    _ticks(plug, clock, 40)
    assert len(_texts(plug.logger.error)) == 1
    # The rival goes away; our next attempt binds and serves.
    clock["bound_at"], clock["bound_runs"] = clock["t"], 40
    clock["runner"].listen_pids = [33602]
    clock["runner"].ps_lines = ["33602 node /ours/MatterServer.js --port 5580"]
    _ticks(plug, clock, 1)
    resolved = [t for t in _texts(plug.logger.info) if "resolved" in t]
    assert len(resolved) == 1 and "start-up problem" in resolved[0]
    _ticks(plug, clock, 40)
    assert len([t for t in _texts(plug.logger.info) if "resolved" in t]) == 1
    errors = _texts(plug.logger.error)
    assert len(errors) == 1 and "33602" not in errors[0]


@pytest.mark.parametrize("binds_after", [0, 16])     # bound when sampled / binds 16 s into its life
def test_restarts_minutes_apart_are_never_a_loop(plug, tmp_path, monkeypatch, binds_after):
    """runs 3 at the first check, then an ordinary restart (a server that exits 1 on
    SIGTERM) every four minutes. A climb measured against a baseline of any age called
    that "keeps failing to start … about every 10 seconds"."""
    from test_server_process import ProcRunner, _sp_proc, launchctl_print_fixture
    clock = {"t": 90_000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    base = launchctl_print_fixture("kickstarted_twice_exit_1")
    pid = int(base.split("\tpid = ", 1)[1].split()[0])
    job = {"runs": 3, "born": clock["t"] - 60}

    def age():
        return int(clock["t"] - job["born"])
    runner = ProcRunner(print_text=lambda: base.replace("\truns = 3\n", f"\truns = {job['runs']}\n", 1),
                        proc_etime=lambda: f"{age() // 60:02d}:{age() % 60:02d}")

    def run(cmd, **kwargs):
        if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"]) or cmd[:1] == ["kill"]:
            raise AssertionError(f"the watchdog must only report, never act: {cmd}")
        runner.listen_pids = [pid] if age() >= binds_after else []
        return runner(cmd, **kwargs)
    agent = _sp_proc(tmp_path, Mock(), run)
    plug.server_process, plug.bridge_process = agent, None
    for minute in range(16):
        if minute and minute % 4 == 0:
            job["runs"] += 1
            job["born"] = clock["t"]
        _ticks(plug, clock, 4)
    assert not plug.logger.error.called, _texts(plug.logger.error)
    assert not [t for t in _texts(plug.logger.warning) if "abandoned" in t]


@pytest.mark.parametrize("fixture", ["kickstarted_twice_exit_1", "kickstarted_twice_signal_death"])
def test_a_healthy_job_restarted_twice_is_not_reported_as_a_loop(plug, tmp_path, monkeypatch, fixture):
    """runs = 3, a young pid and (for a server that exits 1 on SIGTERM) last exit code
    = 1: what `launchctl kickstart -k` twice — or two crashes weeks apart — leaves. The
    counter never climbs again, so no tick may call it a loop; the verification ends
    the normal way once the pid is past the grace window."""
    from test_server_process import ProcRunner, _sp_proc, launchctl_print_fixture
    clock = {"t": 80_000.0}
    start = clock["t"]
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    text = launchctl_print_fixture(fixture)
    pid = int(text.split("\tpid = ", 1)[1].split()[0])
    runner = ProcRunner(print_text=text, listen_pids=[pid],
                        proc_etime=lambda: f"{int(clock['t'] - start + 5) // 60:02d}:{int(clock['t'] - start + 5) % 60:02d}")

    def fatal_if_restarted(cmd, **kwargs):
        if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"]) or cmd[:1] == ["kill"]:
            raise AssertionError(f"the watchdog must only report, never act: {cmd}")
        return runner(cmd, **kwargs)
    agent = _sp_proc(tmp_path, Mock(), fatal_if_restarted)
    agent._bootstrap_verify_after = start                 # due at once, as a reload arms it
    plug.server_process = agent
    plug.bridge_process = None
    for _ in range(20):                                   # 5 minutes of 15 s ticks
        plug._port_conflict_tick()
        clock["t"] += 15
    assert not plug.logger.error.called, _texts(plug.logger.error)
    assert not [t for t in _texts(plug.logger.warning) if "abandoned" in t]
    assert agent.due_for_bootstrap_verification() is None   # ended as CONFLICT_FREE


def test_the_end_of_a_start_up_loop_is_announced_as_that_not_as_a_port_conflict(plug):
    state = {"report": "matter-server keeps failing to start: it exits with code 1 and macOS "
                       "restarts it about every 10 seconds. The last error it logged: storage lock."}
    _plug_with_server(plug, lambda: state["report"])
    plug._port_conflict_tick()
    state["report"] = None
    plug._next_port_check = 0.0
    plug._port_conflict_tick()
    info = " ".join(_texts(plug.logger.info))
    assert "start-up problem reported earlier is resolved" in info
    assert "port conflict" not in info


@pytest.mark.parametrize("alive_for,fatal", [
    (1, "[storage-lock] Storage is locked by another process (pid 607)"),   # ~1 s attempts
    (9, "some other startup failure"),                                      # ~9 s attempts
])
@pytest.mark.parametrize("phase", [0, 0.5, 4, 8.5, 9.5])
def test_a_respawn_loop_of_short_lived_pids_is_reported_not_abandoned(plug, tmp_path, monkeypatch,
                                                                      alive_for, fatal, phase):
    """Port FREE, so nobody else holds it. Before #374 the report was None in every
    phase, the verdict alternated PENDING/DEAD by luck of sampling, and after
    2*STARTUP_GRACE_SECONDS the verification was abandoned with a warning saying
    the server was NOT necessarily unhealthy — then the interval check stayed
    quiet for ever."""
    agent, clock = _respawning_controller(tmp_path, monkeypatch, alive_for=alive_for, phase=phase,
                                          listen_pids=[], fatal=fatal)
    plug.server_process = agent
    plug.bridge_process = None
    for _ in range(60):                                   # 15 minutes of 15 s watchdog ticks
        plug._port_conflict_tick()
        clock["t"] += 15
    errors = [t for t in _texts(plug.logger.error) if "keeps failing to start" in t]
    assert len(errors) == 1, _texts(plug.logger.error)
    assert fatal.split("] ")[-1] in errors[0]              # the cause, from the err log
    assert not [t for t in _texts(plug.logger.warning) if "abandoned" in t]
    assert not [t for t in _texts(plug.logger.info) if "resolved" in t]
    assert agent.due_for_bootstrap_verification() is None   # a verdict was reached and cleared


@pytest.mark.parametrize("phase", [0, 4, 8.5, 9.5])
def test_a_respawning_controller_behind_a_rival_is_reported_once_and_never_resolved(
        plug, tmp_path, monkeypatch, phase):
    """A rival (pid 777) holds the port. The old conflict message named OUR pid, new on
    every respawn, so it was logged again every interval; and a sample between
    respawns read None, after which "now owns port … resolved" could be logged
    while the rival still held it."""
    agent, clock = _respawning_controller(
        tmp_path, monkeypatch, alive_for=9, phase=phase, listen_pids=[777],
        fatal="listen EADDRINUSE: address already in use 127.0.0.1:5580")
    plug.server_process = agent
    plug.bridge_process = None
    for _ in range(80):                                   # 20 minutes: several interval checks
        plug._port_conflict_tick()
        clock["t"] += 15
    errors = _texts(plug.logger.error)
    assert len(errors) == 1, errors
    assert "777" in errors[0] and "EADDRINUSE" in errors[0]
    assert not [t for t in _texts(plug.logger.info) if "resolved" in t]
    assert not [t for t in _texts(plug.logger.warning) if "abandoned" in t]


def test_a_concurrent_rearm_during_the_probe_survives_a_stale_clear(plug):
    """Compare-and-clear (#187 review): a re-arm that lands on another thread
    (a menu restart) DURING this tick's slow port_conflict_report() call must
    not be wiped by a clear that only ever observed the OLD deadline."""
    now = time.monotonic()
    old_deadline = now - 1
    new_deadline = now + STARTUP_GRACE_SECONDS

    class _RaceAgent:
        def __init__(self):
            self.spec = SimpleNamespace(port=5580, package="matter-server")
            self.log_dir = "/tmp/fake-log-dir"
            self._deadline = old_deadline
            self._rearm_to = new_deadline

        def port_conflict_report(self):
            if self._rearm_to is not None:            # simulates the concurrent re-arm
                self._deadline = self._rearm_to
                self._rearm_to = None
            return None

        def due_for_bootstrap_verification(self):
            return self._deadline

        def clear_bootstrap_verification(self, observed):
            if self._deadline == observed:
                self._deadline = None

        def post_bootstrap_verdict(self):
            return VERDICT_CONFLICT_FREE

        def managed_job_has_pid(self):
            return True

    agent = _RaceAgent()
    plug.server_process = agent
    plug._port_conflict_tick()
    assert agent.due_for_bootstrap_verification() == new_deadline, "the new arming must survive"


def test_a_stop_during_the_probe_is_not_reported_as_a_dead_bootstrap(plug):
    """#366 item 3, narrow race: the tick reads the due token, then spends seconds
    in the port-conflict report. A deliberate stop (`uninstall()`) landing in that
    gap disarms the check; the job having no pid is then the user's doing, not a
    crash, and the ERROR must not fire."""
    deadline = time.monotonic() - 1

    class _Agent:
        def __init__(self):
            self.spec = SimpleNamespace(port=5580, package="matter-server")
            self.log_dir = "/tmp/fake-log-dir"
            self._deadline = deadline

        def port_conflict_report(self):
            self._deadline = None                     # uninstall() ran mid-report
            return None

        def due_for_bootstrap_verification(self):
            return self._deadline

        def clear_bootstrap_verification(self, observed):
            if self._deadline == observed:
                self._deadline = None

        def post_bootstrap_verdict(self):
            return VERDICT_DEAD

        def managed_job_has_pid(self):
            return False

    plug.server_process = _Agent()
    plug._port_conflict_tick()
    assert not plug.logger.error.called


def test_both_agents_due_simultaneously_are_each_handled_independently(plug):
    now = time.monotonic()
    server = _fake_agent(5580, "matter-server", None, due_bootstrap=now)
    server.clear_bootstrap_verification = Mock()
    bridge = _fake_agent(5581, "indigo-matter-bridge", None, due_bootstrap=now)
    bridge.clear_bootstrap_verification = Mock()
    plug.server_process = server
    plug.bridge_process = bridge
    plug._port_conflict_tick()
    server.clear_bootstrap_verification.assert_called_once_with(now)
    bridge.clear_bootstrap_verification.assert_called_once_with(now)


def test_unknown_node_that_matter_server_also_lacks_is_still_a_404(plug):
    """The #184 fix must not turn a documented 404 into a 200 (API.md §3.3).

    Review catch: making NodeNotExists set fabric_removed=True made the 404 branch
    unreachable, so any nonsense node id — a typo, an id from a long-dropped node —
    answered "decommissioned" with an empty device list.
    """
    from protocol import ProtocolError

    async def scenario():
        async def gone(node_id):
            raise ProtocolError(5, f"Node {node_id} does not exist")
        plug.matter = SimpleNamespace(remove_node=gone)
        plug.device_sync.knows_node = lambda nid: False    # never heard of it
        plug.device_sync.delete_node = lambda nid, forget=True: []
        assert await plug._decommission(9999) is None      # → 404
    asyncio.run(scenario())


def test_a_real_removal_of_a_device_less_node_is_not_a_404(plug):
    # The inverse guard: remove_node SUCCEEDED for a node the plugin had no devices
    # for. Something really was removed, so this must stay a 200 — which is why the
    # 404 test cannot simply be "not fabric_removed".
    async def scenario():
        async def ok(node_id):
            return None
        plug.matter = SimpleNamespace(remove_node=ok)
        plug.device_sync.knows_node = lambda nid: False
        plug.device_sync.delete_node = lambda nid, forget=True: []
        result = await plug._decommission(77)
        assert result is not None and result["fabricRemoved"] is True
    asyncio.run(scenario())


# ===========================================================================
# issue #197 — the retired onTime state announces itself, once
# ===========================================================================

def _relays(mock_indigo_base, *had_the_state):
    """Stub ``indigo.devices.iter("self")`` with relays, each flagged for whether
    its persisted states still carry ``onTime``.

    That flag is the whole point: only relays implementing OnOff's Lighting
    feature ever had the state, so a plain plug must not be counted. ``startup``
    runs before ``deviceStartComm``, so at the moment this is called the states
    still describe the pre-upgrade world.
    """
    mock_indigo_base.devices.iter.return_value = [
        SimpleNamespace(id=index, deviceTypeId="matterRelay",
                        states={"onOffState": False,
                                **({"onTime": 0} if had else {})})
        for index, had in enumerate(had_the_state, start=1)
    ]


def _count_logged(plug):
    """The %d argument the notice was actually formatted with."""
    return plug.logger.info.call_args.args[-1]


def test_the_retired_onTime_state_is_announced_to_a_user_who_had_it(
        plug, mock_indigo_base):
    """Removing a state breaks any trigger bound to it with nothing in the log to
    connect the two — the asymmetry ADR-0003 records. So the removal says so."""
    _relays(mock_indigo_base, True, True)
    plug._announce_retired_on_time_state()
    notice = str(plug.logger.info.call_args)
    assert "'onTime' state" in notice, "name the STATE — that is what a trigger binds to"
    assert not plug.logger.exception.called


def test_the_notice_says_the_state_stays_bound_and_flagged_unused(
        plug, mock_indigo_base):
    """Workspace ADR-0007 keeps the ``onTime`` state instead of withdrawing it,
    so the old wording (an orphaned trigger that must be deleted or rebuilt) no
    longer applies — a trigger built on the ``onTime`` state stays bound, it
    just never fires. The notice must say the setting is gone from the dialog,
    that the state stays and is shown as '<unused>', name the still-working
    remedy, and name the state on both surfaces a user might be looking at:
    the device inspector (the KEY, 'onTime') and the trigger editor (the
    LABEL, 'OnTime (retired)') — without claiming anything is broken."""
    _relays(mock_indigo_base, True)
    plug._announce_retired_on_time_state()
    notice = str(plug.logger.info.call_args)
    assert "'onTime' state" in notice
    assert "'OnTime (retired)'" in notice
    assert "stays on the device" in notice
    assert "any trigger already built on it stays bound" in notice
    assert "'<unused>'" in notice
    assert "Auto-off after X minutes" in notice
    for word in ("error", "fail", "warning", "problem"):
        assert word not in notice.lower()


def test_only_devices_that_ACTUALLY_HAD_the_state_are_counted(plug, mock_indigo_base):
    """The count is per device that had it, not per relay. Only Lighting-feature
    plugs ever carried it (#190 withdrew it from the rest — two in four on the dev
    fabric), and telling the others their triggers may have broken sends them
    hunting for a breakage that could not have happened.

    Asserts the formatted ARGUMENT, not a substring: '1' appears in the message
    unconditionally, inside 'See issue #197.'
    """
    _relays(mock_indigo_base, True, False, True, False)
    plug._announce_retired_on_time_state()
    assert _count_logged(plug) == 2, "4 relays, 2 of which had the state"


def test_the_notice_is_not_shown_to_a_user_who_never_had_the_state(
        plug, mock_indigo_base):
    """Relays without the Lighting feature never saw the field. An INFO about a
    setting they never had is the report noise #191 was careful to avoid."""
    _relays(mock_indigo_base, False, False)
    plug._announce_retired_on_time_state()
    assert plug.logger.info.call_args_list == []


def test_the_notice_fires_once_and_never_again(plug, mock_indigo_base):
    """Every startup would otherwise repeat it — which is how a one-off notice
    becomes wallpaper and stops being read."""
    _relays(mock_indigo_base, True)
    plug._announce_retired_on_time_state()
    assert len(plug.logger.info.call_args_list) == 1
    plug._announce_retired_on_time_state()
    assert len(plug.logger.info.call_args_list) == 1


def test_the_flag_is_COMMITTED_not_just_set_in_memory(plug, mock_indigo_base):
    """pluginPrefs without savePluginPrefs survives only until the plugin stops,
    so the notice would return on every reload — the trap diagnostics_menu_mixin
    documents for the survey log. Asserts the flush, which a two-call test against
    one in-memory dict cannot see."""
    from plugin_constants import ON_TIME_RETIRED_PREF
    _relays(mock_indigo_base, True)
    plug._announce_retired_on_time_state()
    assert plug.pluginPrefs[ON_TIME_RETIRED_PREF] is True
    assert mock_indigo_base.server.savePluginPrefs.called, "set in memory only"


def test_the_question_is_banked_even_when_there_is_nothing_to_say(plug, mock_indigo_base):
    """A user with no affected devices must not be re-scanned on every startup
    either — the flag records "asked", not "logged"."""
    from plugin_constants import ON_TIME_RETIRED_PREF
    _relays(mock_indigo_base, False)
    plug._announce_retired_on_time_state()
    assert plug.pluginPrefs[ON_TIME_RETIRED_PREF] is True


def test_a_broken_device_scan_never_stops_startup(plug, mock_indigo_base):
    """A cosmetic notice that can stop the plugin starting is worse than no
    notice. Startup calls this before the runtime exists."""
    from plugin_constants import ON_TIME_RETIRED_PREF
    mock_indigo_base.devices.iter.side_effect = RuntimeError("database busy")
    plug._announce_retired_on_time_state()
    assert plug.logger.exception.called
    assert ON_TIME_RETIRED_PREF not in plug.pluginPrefs, (
        "a transient failure must leave the notice to retry, not bank it unsaid")


def test_startup_really_emits_the_notice(plugin_mod, mock_indigo_base, monkeypatch):
    """The WIRING, driven through the real startup() rather than asserted on the
    source. Every test above calls the method directly, so deleting the call from
    startup() left the whole suite green — the feature could be disconnected
    entirely without a single failure.

    Same collaborator fakes as the other startup tests; ServerProcess in
    particular MUST stay patched (#104 — an unpatched one deletes the developer's
    live LaunchAgent).
    """
    class FakeMatter:
        def __init__(self, proto, logger, prefs, **kw):
            pass

        def run(self):
            return None

    class FakeRuntimeObj:
        is_running = True

        def start(self):
            pass

        def submit(self, coro):
            if hasattr(coro, "close"):
                coro.close()
            return Mock()

    monkeypatch.setattr(plugin_mod, "MatterClient", FakeMatter)
    monkeypatch.setattr(plugin_mod, "AsyncRuntime", lambda logger: FakeRuntimeObj())
    monkeypatch.setattr(plugin_mod, "CommissionJobs", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "HttpApi", lambda *a, **k: Mock())
    monkeypatch.setattr(plugin_mod, "ServerProcess", lambda *a, **k: Mock())
    mock_indigo_base.devices.iter.return_value = [
        SimpleNamespace(id=1, deviceTypeId="matterRelay",
                        states={"onOffState": False, "onTime": 0}),
    ]

    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p._version = "2026.0.1"
    p._subscribed_to_devices = False
    p.pluginPrefs = _IndigoDict({})
    p.proto = object()
    p.registry = object()
    p.device_sync = Mock()
    p.runtime = None
    p.server_process = None

    p.startup()
    assert any("'onTime' state" in str(call) for call in p.logger.info.call_args_list), \
        "startup() never announced the retired state"


# ---------------------------------------------------------------------------
# matter-server version drift (issue #75)
# ---------------------------------------------------------------------------
OLD = "matter-server/0.6.8 (matter.js/0.17.0)"


def _drift_plug(plug, sdk_version, managed=True):
    from server_process import PINNED_VERSION
    plug._pinned = PINNED_VERSION
    plug.matter = LabelMatter("Indigo")
    plug.matter.uri = "ws://nas.local:5580/ws"
    plug.matter.server_info = {}
    if sdk_version is not None:
        plug.matter.server_info["sdk_version"] = sdk_version
    plug.server_process = Mock() if managed else None
    return plug


def _warning_texts(plug):
    return [c[0][0] % c[0][1:] for c in plug.logger.warning.call_args_list]


def _info_texts(plug):
    return [c[0][0] % c[0][1:] for c in plug.logger.info.call_args_list]


def test_drift_warns_once_in_managed_mode(plug):
    from server_process import BACKUP_MENU, INSTALL_MENU
    _drift_plug(plug, OLD)
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())  # reconnect churn
    assert plug.logger.warning.call_count == 1
    msg = _warning_texts(plug)[0]
    assert "0.6.8" in msg and plug._pinned in msg
    assert f"Plugins ▸ Matter ▸ {BACKUP_MENU}, then Plugins ▸ Matter ▸ {INSTALL_MENU}" in msg
    plug.device_sync.reconcile_all.assert_called()


def test_drift_warns_an_install_still_on_the_previous_pin(plug):
    # Issue #374: updating the plugin leaves matter-server 1.2.2 running until the user
    # runs the install menu item. That server must be called outdated, with the backup
    # step named first, not passed over as current.
    from server_process import BACKUP_MENU, INSTALL_MENU
    _drift_plug(plug, "matter-server/1.2.2 (matter.js/0.17.5-alpha.0-20260710-82b39217b)")
    asyncio.run(plug._resync())
    texts = _warning_texts(plug)
    assert len(texts) == 1
    assert "1.2.2" in texts[0] and plug._pinned in texts[0]
    assert f"Plugins ▸ Matter ▸ {BACKUP_MENU}, then Plugins ▸ Matter ▸ {INSTALL_MENU}" in texts[0]


def test_drift_rewarns_for_a_different_running_version(plug):
    _drift_plug(plug, OLD)
    asyncio.run(plug._resync())
    plug.matter.server_info["sdk_version"] = "matter-server/1.0.0 (matter.js/0.17.0)"
    asyncio.run(plug._resync())
    texts = _warning_texts(plug)
    assert len(texts) == 2 and "1.0.0" in texts[1]


def test_drift_silent_after_upgrade_to_the_pin(plug):
    _drift_plug(plug, OLD)
    asyncio.run(plug._resync())
    plug.matter.server_info["sdk_version"] = f"matter-server/{plug._pinned} (matter.js/0.17.0)"
    asyncio.run(plug._resync())
    assert plug.logger.warning.call_count == 1
    assert not any("ahead" in t for t in _info_texts(plug))


def test_drift_silent_when_equal(plug):
    _drift_plug(plug, None)
    plug.matter.server_info["sdk_version"] = f"matter-server/{plug._pinned} (matter.js/0.17.0)"
    asyncio.run(plug._resync())
    plug.logger.warning.assert_not_called()
    assert not any("ahead" in t for t in _info_texts(plug))


def test_drift_newer_logs_info_once(plug):
    _drift_plug(plug, "matter-server/9.9.9 (matter.js/1)")
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    plug.logger.warning.assert_not_called()
    ahead = [t for t in _info_texts(plug) if "ahead" in t]
    assert len(ahead) == 1 and "9.9.9" in ahead[0] and "installs" in ahead[0]
    assert "tested against" not in ahead[0]


def test_drift_unmanaged_older_is_one_info_naming_the_server(plug):
    from server_process import INSTALL_MENU
    _drift_plug(plug, OLD, managed=False)
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    plug.logger.warning.assert_not_called()
    notes = [t for t in _info_texts(plug) if "0.6.8" in t]
    assert len(notes) == 1
    assert "ws://nas.local:5580/ws" in notes[0] and plug._pinned in notes[0]
    assert INSTALL_MENU not in notes[0]


def test_drift_unreadable_version_is_warned_once(plug):
    _drift_plug(plug, "matter-server 1.2.2")
    asyncio.run(plug._resync())
    asyncio.run(plug._resync())
    texts = _warning_texts(plug)
    assert len(texts) == 1
    assert "could not read" in texts[0] and "matter-server 1.2.2" in texts[0]


def test_drift_warns_even_when_reconcile_cannot_list_nodes(plug):
    _drift_plug(plug, OLD)
    plug.matter.get_nodes = AsyncMock(side_effect=RuntimeError("server wedged"))
    asyncio.run(plug._resync())
    assert any("0.6.8" in t for t in _warning_texts(plug))


def test_drift_runs_after_fabric_label_and_before_reconcile(plug):
    order = []
    _drift_plug(plug, OLD)
    plug.matter.label = "HomeAssistant"
    plug.matter.set_default_fabric_label = AsyncMock(
        side_effect=lambda label: (order.append("label"), setattr(plug.matter, "label", label)))
    plug.logger.warning.side_effect = lambda *_a, **_k: order.append("drift")
    plug.device_sync.reconcile_all.side_effect = lambda *_a, **_k: order.append("reconcile")
    asyncio.run(plug._resync())
    assert order == ["label", "drift", "reconcile"]


def test_drift_helper_failure_never_blocks_reconcile(plug, monkeypatch):
    _drift_plug(plug, OLD)

    def boom(*_a, **_k):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(sys.modules["plugin"], "version_drift", boom)
    asyncio.run(plug._resync())
    plug.device_sync.reconcile_all.assert_called_once()
    plug.logger.warning.assert_not_called()
    plug.logger.exception.assert_called_once()
    assert "could not check" in plug.logger.exception.call_args[0][0]


def test_drift_through_the_real_handshake(plug):
    from fakes import FakeWebSocket, returns, scripted_responder
    from matter_client import MatterClient
    from protocol import Protocol
    from test_golden_real import REAL_SERVER_INFO

    async def scenario():
        fake = FakeWebSocket(server_info=REAL_SERVER_INFO,
                             responder=scripted_responder({"get_fabric_label": {"fabric_label": "Indigo"},
                                                        "start_listening": [], "get_nodes": []}))
        plug.server_process = Mock()
        client = MatterClient(Protocol(), Mock(), {}, connect=lambda uri: returns(fake), on_connect=plug._resync)
        plug.matter = client
        task = asyncio.create_task(client.run())
        for _ in range(200):
            if plug.device_sync.reconcile_all.called:
                break
            await asyncio.sleep(0.01)
        await client.close()
        task.cancel()

    asyncio.run(scenario())
    plug.device_sync.reconcile_all.assert_called()
    texts = _warning_texts(plug)
    assert len(texts) == 1 and "0.6.2" in texts[0]


def test_status_body_reports_pin_and_outdated(plug):
    _drift_plug(plug, OLD)
    plug.matter = SimpleNamespace(connected=True, server_info={"sdk_version": "matter-server/0.6.8"})
    plug.device_sync.node_count = lambda: 0
    body = plug._status_body()
    assert body["matterServerPinnedVersion"] == plug._pinned
    assert body["matterServerVersionStatus"] == "older"
    assert "matterServerOutdated" not in body


from server_process import PINNED_VERSION  # noqa: E402


@pytest.mark.parametrize("info,expected", [
    ({"sdk_version": "matter-server/0.6.8"}, "older"),
    ({"sdk_version": f"matter-server/{PINNED_VERSION} (matter.js/0.18.1)"}, "current"),
    # The previous pin. An install the user has not yet updated through the menu item
    # must read as outdated, not as current (issue #374).
    ({"sdk_version": "matter-server/1.2.2 (matter.js/0.17.5-alpha.0-20260710-82b39217b)"}, "older"),
    ({"sdk_version": "matter-server/1.6.0"}, "older"),
    ({"sdk_version": "matter-server/9.0.0"}, "newer"),
    ({}, "unknown"),
    ({"sdk_version": "garbage"}, "unknown"),
])
def test_status_body_version_status(plug, info, expected):
    _drift_plug(plug, None)
    plug.device_sync.node_count = lambda: 0
    plug.matter = SimpleNamespace(connected=True, server_info=info)
    assert plug._status_body()["matterServerVersionStatus"] == expected


def test_status_body_keeps_last_known_status_while_disconnected(plug):
    _drift_plug(plug, None)
    plug.device_sync.node_count = lambda: 0
    plug.matter = SimpleNamespace(connected=False, server_info={"sdk_version": "matter-server/0.6.8"}, uri="ws://x")
    body = plug._status_body()
    assert body["ready"] is False and body["matterServerVersionStatus"] == "older"


def test_status_body_reports_status_regardless_of_server_location(plug):
    _drift_plug(plug, None, managed=False)
    plug.device_sync.node_count = lambda: 0
    plug.matter = SimpleNamespace(connected=True, server_info={"sdk_version": "matter-server/0.6.8"})
    assert plug._status_body()["matterServerVersionStatus"] == "older"
