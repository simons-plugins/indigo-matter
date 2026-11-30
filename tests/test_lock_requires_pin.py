"""Issue #389: a lock with RequirePinForRemoteOperation (DoorLock 0x0033) on refuses every
lock/unlock Indigo sends (no PIN). The plugin reads the attribute as STATUS ONLY, warns once,
and explains the refusal in the failure line. It is never written and never an Indigo state."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from matter_handlers.door_lock import (
    ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION, DoorLockHandler, pin_required_message,
)
from matter_handlers.registry import HandlerRegistry
from protocol import MatterCommand
from test_device_sync import indigo_env, plugin_cls  # noqa: F401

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
    assert '"Front Door"' in warnings[0].getMessage()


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


def test_lock_state_handling_unchanged():
    assert DoorLockHandler().on_attribute_update(_dev(), 0x0000, 1) == {"onOffState": True, "lockState": "locked"}


# ---------------------------------------------------------------------------
# plugin.py: the failure line
# ---------------------------------------------------------------------------

@pytest.fixture
def plug_env(plugin_cls, indigo_env):  # noqa: F811
    registry = HandlerRegistry()
    stub = SimpleNamespace(
        logger=MagicMock(), registry=registry,
        runtime=SimpleNamespace(submit=lambda coro: SimpleNamespace(result=lambda timeout=None: (_ for _ in ()).throw(
            RuntimeError("Command failed: Failure (0x01)")))),
        matter=SimpleNamespace(send_command=lambda a: None),
        _action_label=lambda a: "LockDoor",
    )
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


def test_failure_line_carries_the_hint_for_a_pin_lock(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()
    stub.registry.handler_for_device(dev).on_attribute_update(dev, ATTR, True)
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False
    line = _error_line(stub)
    assert line.startswith("Matter command to Front Door (LockDoor) failed: Command failed: Failure (0x01)")
    assert line.endswith(pin_required_message("Front Door"))
    dev.setErrorStateOnServer.assert_called_once_with("cmd failed")


def test_failure_line_has_no_hint_for_other_locks_or_unknown_state(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False       # never seen
    assert _error_line(stub) == "Matter command to Front Door (LockDoor) failed: Command failed: Failure (0x01)"
    handler = stub.registry.handler_for_device(dev)
    handler.on_attribute_update(_failing_dev(dev_id=99), ATTR, True)             # a different lock
    handler.on_attribute_update(dev, ATTR, False)
    plugin_cls._send_matter_command(stub, _command(), dev)
    assert "PIN" not in _error_line(stub)


def test_failure_line_has_no_hint_for_other_device_types(plug_env):
    plugin_cls, stub = plug_env
    lock = _failing_dev()
    stub.registry.handler_for_device(lock).on_attribute_update(lock, ATTR, True)
    relay = _failing_dev("matterRelay", dev_id=lock.id)                           # same id, not a lock
    plugin_cls._send_matter_command(stub, _command(), relay)
    assert "PIN" not in _error_line(stub)


def test_a_hint_lookup_that_raises_still_logs_the_original_line(plug_env):
    plugin_cls, stub = plug_env
    dev = _failing_dev()

    def fatal(_dev):
        raise AssertionError("hint lookup blew up")
    stub.registry = SimpleNamespace(handler_for_device=fatal)
    assert plugin_cls._send_matter_command(stub, _command(), dev) is False
    assert _error_line(stub) == "Matter command to Front Door (LockDoor) failed: Command failed: Failure (0x01)"
    dev.setErrorStateOnServer.assert_called_once_with("cmd failed")
