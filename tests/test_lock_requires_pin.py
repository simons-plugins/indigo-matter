"""Issue #389: a lock with RequirePinForRemoteOperation (DoorLock 0x0033) on refuses every
lock/unlock Indigo sends (no PIN). The plugin reads the attribute as STATUS ONLY, warns when it
turns on (once per lock per run, again after off and on), and adds a note to the lock's
command-failure line. It is never written and never an Indigo state."""
from __future__ import annotations

import logging
from concurrent.futures import TimeoutError as FuturesTimeoutError
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from matter_handlers.door_lock import (
    ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION, PIN_FAILURE_NOTE, DoorLockHandler, pin_required_message,
)
from matter_handlers.registry import HandlerRegistry
from protocol import MatterCommand
import protocol
from protocol import MatterEvent
from test_device_sync import LOCK_SETTINGS_NODE, ds, indigo_env, plugin_cls  # noqa: F401
from test_device_sync_replace import coffee  # noqa: F401

ATTR = ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION


def _dev(dev_id=1, name="Front Door"):
    return SimpleNamespace(id=dev_id, name=name, deviceTypeId="matterLock", states={})


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and r.name == "Plugin"]


@pytest.fixture(autouse=True)
def _plugin_logger_reaches_caplog(caplog):
    caplog.set_level(logging.DEBUG, logger="Plugin")


def test_attribute_id_and_subscription():
    assert ATTR == 0x0033
    assert ATTR in DoorLockHandler().attributes_to_subscribe()
    assert "requirePinForRemoteOperation" not in DoorLockHandler.SETTING_STATES.values()
    assert ATTR not in DoorLockHandler.SETTING_STATES


def test_true_warns_once_and_returns_no_state_write(caplog):
    h, dev = DoorLockHandler(), _dev()
    assert h.on_attribute_update(dev, ATTR, True) == {}
    assert h.requires_pin(dev) is True
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == pin_required_message("Front Door")


def test_repeated_true_does_not_warn_again(caplog):
    h, dev = DoorLockHandler(), _dev()
    for _ in range(3):
        assert h.on_attribute_update(dev, ATTR, True) == {}
    assert len(_warnings(caplog)) == 1


def test_false_is_quiet_and_not_required(caplog):
    h, dev = DoorLockHandler(), _dev()
    assert h.on_attribute_update(dev, ATTR, False) == {}
    assert h.requires_pin(dev) is False
    assert _warnings(caplog) == []


def test_unparseable_value_leaves_a_debug_trace_with_the_repr(caplog):
    h, dev = DoorLockHandler(), _dev()
    h.on_attribute_update(dev, ATTR, "yes")
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and r.name == "Plugin"]
    assert len(debug) == 1
    assert "Front Door" in debug[0].getMessage() and repr("yes") in debug[0].getMessage()
    assert _warnings(caplog) == []


def test_forget_returns_a_lock_to_unknown(caplog):
    h, dev = DoorLockHandler(), _dev()
    h.on_attribute_update(dev, ATTR, True)
    h.forget(dev.id)
    assert h.requires_pin(dev) is False
    h.forget(dev.id)                                   # forgetting the unknown is harmless
    h.on_attribute_update(dev, ATTR, True)             # and a fresh True warns again
    assert len(_warnings(caplog)) == 2


def test_never_seen_is_not_required():
    assert DoorLockHandler().requires_pin(_dev()) is False


@pytest.mark.parametrize("garbage", [None, "yes", "true", 5, -1, [], {}, 0.5])
def test_unparseable_is_unknown_and_silent(garbage, caplog):
    h, dev = DoorLockHandler(), _dev()
    assert h.on_attribute_update(dev, ATTR, garbage) == {}
    assert h.requires_pin(dev) is False
    assert _warnings(caplog) == []


@pytest.mark.parametrize("garbage", [None, "yes", 5])
def test_unknown_leaves_earlier_knowledge_alone(garbage, caplog):
    h, dev = DoorLockHandler(), _dev()
    h.on_attribute_update(dev, ATTR, True)
    assert h.on_attribute_update(dev, ATTR, garbage) == {}
    assert h.requires_pin(dev) is True
    assert len(_warnings(caplog)) == 1          # and no second warning when true returns


def test_numeric_zero_and_one_count_as_bools(caplog):
    h, dev = DoorLockHandler(), _dev()
    h.on_attribute_update(dev, ATTR, 1)
    assert h.requires_pin(dev) is True
    h.on_attribute_update(dev, ATTR, 0)
    assert h.requires_pin(dev) is False
    assert len(_warnings(caplog)) == 1


def test_true_false_true_warns_twice(caplog):
    h, dev = DoorLockHandler(), _dev()
    for value in (True, False, True):
        assert h.on_attribute_update(dev, ATTR, value) == {}
    assert len(_warnings(caplog)) == 2


def test_two_locks_are_independent(caplog):
    h = DoorLockHandler()
    a, b = _dev(1, "Front Door"), _dev(2, "Back Door")
    h.on_attribute_update(a, ATTR, True)
    h.on_attribute_update(b, ATTR, False)
    assert h.requires_pin(a) is True and h.requires_pin(b) is False
    h.on_attribute_update(b, ATTR, True)
    msgs = [r.getMessage() for r in _warnings(caplog)]
    assert len(msgs) == 2 and '"Front Door"' in msgs[0] and '"Back Door"' in msgs[1]


# ---------------------------------------------------------------------------
# plugin.py: the failure line
# ---------------------------------------------------------------------------

FAILED = "Command failed: Failure (0x01)"


@pytest.fixture
def plug_env(plugin_cls, indigo_env):  # noqa: F811
    registry = HandlerRegistry()
    stub = SimpleNamespace(
        logger=MagicMock(), registry=registry, fail=RuntimeError(FAILED),
        matter=SimpleNamespace(send_command=lambda a: None),
        _action_label=lambda a: "LockDoor",
    )

    def submit(_coro):
        def result(timeout=None):
            raise stub.fail
        return SimpleNamespace(result=result)

    stub.runtime = SimpleNamespace(submit=submit)
    stub._pin_hint = lambda dev: plugin_cls._pin_hint(stub, dev)
    return plugin_cls, stub


def _command():
    return MatterCommand(node_id=1, endpoint=1, cluster=0x0101, command="LockDoor", args={})


def _failing_dev(device_type="matterLock", dev_id=7, name="Front Door"):
    return SimpleNamespace(id=dev_id, name=name, deviceTypeId=device_type, errorState="",
                           setErrorStateOnServer=MagicMock())


def _error_line(stub):
    call = stub.logger.error.call_args
    return call.args[0] % call.args[1:]


PLAIN_LINE = f"Matter command to Front Door (LockDoor) failed: {FAILED}"


def test_failure_line_carries_the_note_for_a_pin_lock(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()
    stub.registry.handler_for_device(dev).on_attribute_update(dev, ATTR, True)
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False
    assert _error_line(stub) == f"{PLAIN_LINE} {PIN_FAILURE_NOTE}"      # whole line: separator included
    dev.setErrorStateOnServer.assert_called_once_with("cmd failed")


def test_the_note_reads_as_a_standing_fact_not_the_cause():
    assert "on its own" in PIN_FAILURE_NOTE
    assert "is set to require a PIN" in PIN_FAILURE_NOTE
    assert "because" not in PIN_FAILURE_NOTE and "caused" not in PIN_FAILURE_NOTE


def test_a_connection_failure_on_a_pin_lock_also_carries_the_note(plug_env):
    """Decision: the note goes on every non-timeout failure of such a lock, whatever the error."""
    plugin_cls, stub = plug_env
    stub.fail = ConnectionError("matter-server is not connected")
    dev = _failing_dev()
    stub.registry.handler_for_device(dev).on_attribute_update(dev, ATTR, True)
    plugin_cls._send_matter_command(stub, _command(), dev)
    assert _error_line(stub) == (
        f"Matter command to Front Door (LockDoor) failed: matter-server is not connected {PIN_FAILURE_NOTE}")


def test_a_timeout_on_a_pin_lock_gets_no_note(plug_env):
    """Decision: a refusal is a fast status reply, not a timeout, so a timeout is not explained by the PIN."""
    plugin_cls, stub = plug_env
    stub.fail = FuturesTimeoutError()
    dev = _failing_dev()
    stub.registry.handler_for_device(dev).on_attribute_update(dev, ATTR, True)
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False
    stub.logger.error.assert_called_once_with("Matter command to %s (%s) timed out", "Front Door", "LockDoor")
    dev.setErrorStateOnServer.assert_called_once_with("timeout")


def test_failure_line_has_no_note_for_other_locks_or_unknown_state(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False       # never seen
    assert _error_line(stub) == PLAIN_LINE
    handler = stub.registry.handler_for_device(dev)
    handler.on_attribute_update(_failing_dev(dev_id=99), ATTR, True)             # a different lock
    handler.on_attribute_update(dev, ATTR, False)
    plugin_cls._send_matter_command(stub, _command(), dev)
    assert _error_line(stub) == PLAIN_LINE


def test_failure_line_never_consults_the_registry_for_other_device_types(plug_env):
    """Fatal: the matterLock type check must run first, so a non-lock never reaches the registry."""
    plugin_cls, stub = plug_env
    asked = []

    def fatal(dev):
        asked.append(dev.id)
        raise AssertionError("registry consulted for a non-lock")
    stub.registry = SimpleNamespace(handler_for_device=fatal)
    relay = _failing_dev("matterRelay")
    plugin_cls._send_matter_command(stub, _command(), relay)
    assert asked == []
    assert _error_line(stub) == PLAIN_LINE


def test_no_handler_for_the_device_logs_the_original_line(plug_env):
    plugin_cls, stub = plug_env
    stub.registry = SimpleNamespace(handler_for_device=lambda dev: None)
    plugin_cls._send_matter_command(stub, _command(), _failing_dev())
    assert _error_line(stub) == PLAIN_LINE
    stub.logger.debug.assert_not_called()      # a clean "no handler", not an AttributeError swallowed


def test_a_hint_lookup_that_raises_still_logs_the_original_line(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()

    def fatal(_dev):
        raise AssertionError("hint lookup blew up")
    stub.registry = SimpleNamespace(handler_for_device=fatal)
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False
    assert _error_line(stub) == PLAIN_LINE
    dev.setErrorStateOnServer.assert_called_once_with("cmd failed")
    stub.logger.debug.assert_called_once()                   # the swallow leaves a trace
    assert "hint lookup blew up" in stub.logger.debug.call_args.args[-1].__str__()


# ---------------------------------------------------------------------------
# End to end: the handler instance that records is the one the plugin asks
# ---------------------------------------------------------------------------

def _plugin_stub(registry):
    return SimpleNamespace(logger=MagicMock(), registry=registry)


def test_a_live_report_reaches_the_plugin_hint_through_the_real_registry(ds, indigo_env, plugin_cls, caplog):  # noqa: F811
    _indigo, devices = indigo_env
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")            # snapshot says False
    dev = devices[ds.lookup(0x39, 1)]
    assert plugin_cls._pin_hint(_plugin_stub(ds.registry), dev) == ""
    ds.handle_event(MatterEvent(kind=protocol.EVT_ATTRIBUTE_UPDATED, node_id=0x39, endpoint=1,
                                cluster=0x0101, attribute=0x0033, value=True))
    assert plugin_cls._pin_hint(_plugin_stub(ds.registry), dev) == " " + PIN_FAILURE_NOTE
    assert [r.getMessage() for r in _warnings(caplog)] == [pin_required_message(dev.name)]


def test_a_start_up_snapshot_reaches_the_plugin_hint_through_the_real_registry(ds, indigo_env, plugin_cls, caplog):  # noqa: F811
    import copy
    _indigo, devices = indigo_env
    raw = copy.deepcopy(LOCK_SETTINGS_NODE)
    raw["attributes"]["1/257/51"] = True
    ds.create_from_raw(raw, "Side Gate")
    dev = devices[ds.lookup(0x39, 1)]
    assert plugin_cls._pin_hint(_plugin_stub(ds.registry), dev) == " " + PIN_FAILURE_NOTE
    assert [r.getMessage() for r in _warnings(caplog)] == [pin_required_message(dev.name)]


# ---------------------------------------------------------------------------
# Node replace: the remembered value must not outlive the old node
# ---------------------------------------------------------------------------

def test_replace_node_forgets_each_rebound_device(ds, coffee):  # noqa: F811
    forgotten = []
    spy = SimpleNamespace(forget=forgotten.append)
    ds.registry.handler_for_device = lambda dev: spy
    result = ds.replace_node(coffee.plan)
    assert sorted(forgotten) == sorted(result.rebound) == sorted(d.id for d in coffee.old_devs)


def test_a_forget_that_raises_cannot_break_the_replace(ds, coffee):  # noqa: F811
    def boom(_dev_id):
        raise RuntimeError("forget blew up")
    ds.registry.handler_for_device = lambda dev: SimpleNamespace(forget=boom)
    result = ds.replace_node(coffee.plan)
    assert sorted(result.rebound) == sorted(d.id for d in coffee.old_devs) and result.skipped == []


def test_replace_node_clears_a_lock_remembered_pin_requirement(ds, coffee):  # noqa: F811
    """Through the real registry: the old relay stands in for a lock by being asked for the lock handler."""
    handler = DoorLockHandler()
    dev = coffee.old_relay
    handler.on_attribute_update(dev, ATTR, True)
    assert handler.requires_pin(dev) is True
    ds.registry.handler_for_device = lambda d: handler
    ds.replace_node(coffee.plan)
    assert handler.requires_pin(dev) is False
