"""Issues #402 and #390 item 2: a write that changes nothing must not be made.

Measured on Indigo 2026.1: ANY state write moves ``lastSuccessfulComm`` /
``lastChanged`` (even for an unchanged value, even with ``clearErrorState=False``),
and a batch ``updateStatesOnServer`` always clears the device error flag. So a
start-up placeholder or a reachability write that re-states what the device already
holds must not be written at all, and neither those nor an optimistic colour echo may
clear an "unreachable" flag (the echo has no no-change check; it only stops clearing
the error flag). Writes are made FATAL (they raise) where the test is
asserting one did not happen.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from indigo_fakes import FakeDev
from test_device_sync import indigo_env, ds, RELAY_NODE, _with_node_evidence  # noqa: F401
from test_plugin_module import plugin_cls  # noqa: F401
from matter_handlers.color_control import ColorControlHandler

# Writes to a state Devices.xml does not declare fail here as they do on a live server (#391).
pytestmark = pytest.mark.usefixtures("strict_device_states")


class _Boom(RuntimeError):
    pass


def _fatal(dev):
    """Make any state write on ``dev`` raise (and record that it was tried)."""
    dev.attempts = []

    def _batch(kvlist):
        dev.attempts.append(("batch", kvlist))
        raise _Boom("batch write")

    def _single(key, *args, **kwargs):
        dev.attempts.append(("single", key))
        raise _Boom("single write")

    dev.updateStatesOnServer = _batch
    dev.updateStateOnServer = _single
    return dev


def _relay(dev_id=1, states=None):
    return FakeDev(dev_id, "Plug", "matterRelay", {"nodeId": "42", "endpointId": "1"}, states)


# ---------------------------------------------------------------------------
# _write_keeping_error: skip only a write that would change nothing
# ---------------------------------------------------------------------------
def test_unchanged_value_and_uivalue_is_not_written(ds):
    dev = _fatal(_relay(states={"onTime": 0, "onTime.ui": "<unused>"}))
    failed = ds._write_keeping_error(dev, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}])
    assert failed == set()          # skipped is not failed
    assert dev.attempts == []       # and nothing was even tried


def test_changed_ui_value_only_is_written(ds):
    dev = _relay(states={"onTime": 0, "onTime.ui": "unknown"})
    ds._write_keeping_error(dev, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}])
    assert [c["key"] for c in dev.single_key_calls] == ["onTime"]


def test_changed_value_is_written(ds):
    dev = _relay(states={"onTime": 0, "onTime.ui": "<unused>"})
    ds._write_keeping_error(dev, [{"key": "onTime", "value": 5, "uiValue": "<unused>"}])
    assert len(dev.single_key_calls) == 1


def test_no_ui_value_but_device_holds_one_is_written(ds):
    dev = _relay(states={"onTime": 0, "onTime.ui": "<unused>"})
    ds._write_keeping_error(dev, [{"key": "onTime", "value": 0}])
    assert len(dev.single_key_calls) == 1


def test_no_ui_value_and_none_held_is_skipped(ds):
    dev = _fatal(_relay(states={"onTime": 7}))
    assert ds._write_keeping_error(dev, [{"key": "onTime", "value": 7}]) == set()
    assert dev.attempts == []


def test_a_duplicate_key_in_one_kvlist_is_not_skipped_against_the_snapshot(ds):
    """``dev.states`` is a snapshot: after [X=A] is written it still reads H, so the
    second X=H (which equals the snapshot) must still be written or the device ends at A."""
    dev = _relay(states={"settingsError": "H", "settingsError.ui": "h"})
    calls = []
    dev.updateStateOnServer = lambda key, value=None, **kw: calls.append((key, value))
    ds._write_keeping_error(dev, [{"key": "settingsError", "value": "A", "uiValue": "a"},
                                  {"key": "settingsError", "value": "H", "uiValue": "h"}])
    assert calls == [("settingsError", "A"), ("settingsError", "H")]


def test_apply_states_with_default_clear_error_still_writes_a_held_value(ds, indigo_env):
    """The skip is limited to clear_error=False: a fresh reading from a reachable device
    must keep moving the timestamp."""
    _indigo, devices = indigo_env
    dev = _relay(5, {"onTime": 0, "onTime.ui": "<unused>"})
    devices.add(dev)
    batches = []
    real = dev.updateStatesOnServer
    dev.updateStatesOnServer = lambda kvlist: (batches.append(kvlist), real(kvlist))[1]
    ds.apply_states(5, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}])
    assert len(batches) == 1 and batches[0][0]["key"] == "onTime"


def test_a_state_the_device_does_not_hold_is_written(ds):
    dev = _relay()
    # onTime: declared in Devices.xml for a relay but not held by this device yet
    ds._write_keeping_error(dev, [{"key": "onTime", "value": 0, "uiValue": "x"}])
    assert len(dev.single_key_calls) == 1


def test_false_against_held_zero_is_a_change(ds):
    dev = _relay(states={"startUpOnOff": 0})
    ds._write_keeping_error(dev, [{"key": "startUpOnOff", "value": False}])
    assert len(dev.single_key_calls) == 1


def test_true_against_held_one_is_a_change(ds):
    dev = _relay(states={"startUpOnOff": 1})
    ds._write_keeping_error(dev, [{"key": "startUpOnOff", "value": True}])
    assert len(dev.single_key_calls) == 1


def test_unreadable_states_means_write_as_before(ds):
    class _Unreadable(dict):
        def __contains__(self, _key):
            raise _Boom("states unreadable")

    dev = _relay()
    dev.states = _Unreadable()
    ds._write_keeping_error(dev, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}])
    assert len(dev.single_key_calls) == 1


def test_only_the_unchanged_key_is_skipped(ds):
    dev = _relay(states={"startUpOnOff": 1, "startUpOnOff.ui": "one", "onTime": 1, "onTime.ui": "one"})
    ds._write_keeping_error(dev, [{"key": "startUpOnOff", "value": 1, "uiValue": "one"},
                                  {"key": "onTime", "value": 2, "uiValue": "two"}])
    assert [c["key"] for c in dev.single_key_calls] == ["onTime"]


def test_unchanged_setting_state_still_counts_as_read(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = FakeDev(7, "Lock", "matterLock", {"nodeId": "5", "endpointId": "1"},
                  {"autoRelockTime": 30, "autoRelockTime.ui": "30"})
    devices.add(dev)
    _fatal(dev)
    assert not ds.setting_primed(7, "autoRelockTime")
    failed = ds.apply_states(7, [{"key": "autoRelockTime", "value": 30, "uiValue": "30"}],
                             clear_error=False)
    assert failed == set()
    assert ds.setting_primed(7, "autoRelockTime")


# ---------------------------------------------------------------------------
# deviceStartComm placeholders (#402)
# ---------------------------------------------------------------------------
def _start(plugin_cls, ds, dev):
    stub = SimpleNamespace(logger=ds.logger, device_sync=ds)
    stub._prime_retired_on_time_state = lambda d: plugin_cls._prime_retired_on_time_state(stub, d)
    stub._prime_absent_node_energy_state = lambda d: plugin_cls._prime_absent_node_energy_state(stub, d)
    plugin_cls.deviceStartComm(stub, dev)


def _unreachable(dev):
    dev.setErrorStateOnServer("unreachable")


def test_relay_restart_with_placeholder_in_place_writes_nothing(plugin_cls, ds, indigo_env):
    _indigo, devices = indigo_env
    # startUpOnOff.ui: the "unknown" display a restart would otherwise re-write
    dev = _relay(5, {"onOffState": False, "onTime": 0, "onTime.ui": "<unused>",
                     "startUpOnOff": 0, "startUpOnOff.ui": "unknown"})
    devices.add(dev)
    _unreachable(dev)
    _fatal(dev)
    _start(plugin_cls, ds, dev)
    assert dev.attempts == []
    assert dev.errorState == "unreachable"


def test_relay_first_start_writes_placeholder_and_keeps_error(plugin_cls, ds, indigo_env):
    _indigo, devices = indigo_env
    dev = _relay(5, {"onOffState": False})
    devices.add(dev)
    _unreachable(dev)
    _start(plugin_cls, ds, dev)
    assert dev.states["onTime.ui"] == "<unused>"
    assert dev.errorState == "unreachable"


def test_relay_without_start_up_on_off_restart_declares_and_writes_nothing(
        plugin_cls, ds, indigo_env, mock_indigo_base, mock_logger):
    """The live 2026-11-29 case: the unit does not implement StartUpOnOff (a positive NO
    persisted last run), the AttributeList cache is cold at start, and the node is
    unreachable. The state must not be re-declared (a re-declare plus the "unknown"
    display write is what moved lastSuccessfulComm), and nothing may be written."""
    from test_plugin_module import _state_list_plugin
    _indigo, devices = indigo_env
    dev = _relay(5, {"onOffState": False, "onTime": 0, "onTime.ui": "<unused>"})
    devices.add(dev)
    _unreachable(dev)
    _fatal(dev)
    dev.states.pop("startUpOnOff", None)        # the observed device holds no such state
    dev.states.pop("startUpOnOff.ui", None)
    real = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {})
    real.device_sync = ds                       # the real, cold cache
    real.removed_state_log.record(5, "startUpOnOff")
    declared = []

    def refresh():
        keys = [state["Key"] for state in real.getDeviceStateList(dev)]
        declared.append(keys)
        for key in keys:                        # Indigo adds a declared state at its default 0
            dev.states.setdefault(key, 0)

    dev.stateListOrDisplayStateIdChanged = refresh
    _start(plugin_cls, ds, dev)
    assert declared and "startUpOnOff" not in declared[0]
    assert "startUpOnOff" not in dev.states
    assert dev.attempts == []
    assert dev.errorState == "unreachable"


def _node(dev_id=6, states=None):
    return FakeDev(dev_id, "Node", "matterNode", {"nodeId": "42"}, states)


def test_node_restart_with_placeholder_in_place_writes_nothing(plugin_cls, ds, indigo_env):
    _indigo, devices = indigo_env
    dev = _node(states={"curEnergyLevel": 0, "curEnergyLevel.ui": "<no meter>",
                        "accumEnergyTotal": 0, "accumEnergyTotal.ui": "<no meter>",
                        "reachable": False, "reachable.ui": "unreachable"})
    devices.add(dev)
    _unreachable(dev)
    _fatal(dev)
    _start(plugin_cls, ds, dev)
    assert dev.attempts == []
    assert dev.errorState == "unreachable"


def test_node_first_start_writes_placeholder_and_keeps_error(plugin_cls, ds, indigo_env):
    _indigo, devices = indigo_env
    dev = _node()
    devices.add(dev)
    _unreachable(dev)
    _start(plugin_cls, ds, dev)
    assert dev.states["curEnergyLevel.ui"] == "<no meter>"
    assert dev.states["accumEnergyTotal.ui"] == "<no meter>"
    assert dev.errorState == "unreachable"


def test_a_real_zero_reading_replaces_the_no_meter_placeholder(plugin_cls, ds, indigo_env):
    """#417: a metered node whose power and energy read exactly 0 holds the same value as the
    placeholder, and (assumed, see ``indigo_fakes._write_state``) a write of an UNCHANGED energy
    value keeps the display text. So a real reading with no uiValue must be written with
    uiValue="" while the text is "<no meter>", or it shows "<no meter>" until the reading
    changes. Seeded the way production does it: the real placeholder write, then real readings.
    The placeholder write itself (explicit uiValue) is not cleared."""
    _indigo, devices = indigo_env
    dev = _node()
    devices.add(dev)
    _start(plugin_cls, ds, dev)                                  # the real placeholder write
    assert dev.states["curEnergyLevel.ui"] == "<no meter>"
    assert dev.states["accumEnergyTotal.ui"] == "<no meter>"
    ds.apply_states(dev.id, [{"key": "curEnergyLevel", "value": 0.0}])
    assert "curEnergyLevel.ui" not in dev.states
    assert dev.states["accumEnergyTotal.ui"] == "<no meter>"     # untouched: no reading for it
    ds.apply_states(dev.id, [{"key": "accumEnergyTotal", "value": 0.0}])
    assert "accumEnergyTotal.ui" not in dev.states
    ds.apply_states(dev.id, [{"key": "accumEnergyTotal", "value": 0, "uiValue": "<no meter>"}])
    assert dev.states["accumEnergyTotal.ui"] == "<no meter>"     # the placeholder re-write stays


def test_no_meter_text_is_only_cleared_for_the_two_energy_states(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = _node(states={"reachable": True, "reachable.ui": "<no meter>"})
    devices.add(dev)
    assert ds._with_unknown_cleared(dev, [{"key": "reachable", "value": True}]) == \
        [{"key": "reachable", "value": True}]


# ---------------------------------------------------------------------------
# reachable on the node device (#402)
# ---------------------------------------------------------------------------
def _node_with_dev(ds, devices):
    result = ds.create_from_raw(_with_node_evidence(RELAY_NODE), "Office Plug")
    return devices[result["nodeDeviceId"]]


def test_mark_unreachable_twice_does_not_rewrite_reachable(ds, indigo_env):
    _indigo, devices = indigo_env
    node_dev = _node_with_dev(ds, devices)
    ds.mark_unreachable(42)
    assert node_dev.states["reachable"] is False
    _fatal(node_dev)
    ds.mark_unreachable(42)
    assert node_dev.attempts == []
    assert node_dev.errorState == "unreachable"


def test_a_real_reachable_transition_still_writes_and_keeps_the_error(ds, indigo_env):
    _indigo, devices = indigo_env
    node_dev = _node_with_dev(ds, devices)
    assert node_dev.states["reachable"] is True
    node_dev.single_key_calls.clear()
    ds.mark_unreachable(42)
    assert [c["key"] for c in node_dev.single_key_calls] == ["reachable"]
    assert node_dev.single_key_calls[0]["clearErrorState"] is False
    assert node_dev.states["reachable"] is False
    assert node_dev.errorState == "unreachable"


# ---------------------------------------------------------------------------
# colour optimistic echo (#390 item 2)
# ---------------------------------------------------------------------------
def _color(states=None):
    props = {"nodeId": "9", "endpointId": "1", "SupportsColor": True, "SupportsRGB": True,
             "SupportsWhite": True, "SupportsWhiteTemperature": True}   # as color_control creates it
    # a full-colour lamp holds every channel; the echo skips any it lacks (#445)
    return FakeDev(9, "RGB", "matterColorDimmer", props,
                   {"redLevel": 0, "greenLevel": 0, "blueLevel": 0, "whiteLevel": 0, **(states or {})})


def _set_white(dev, mock_indigo_base):
    import indigo
    action = SimpleNamespace(deviceAction=indigo.kDeviceAction.SetColorLevels,
                             actionValue={"whiteLevel": 30, "redLevel": 0,
                                          "greenLevel": 0, "blueLevel": 0})
    return ColorControlHandler().handle_indigo_action(dev, action)


def test_optimistic_echo_keeps_the_error_flag_and_never_uses_the_batch(mock_indigo_base):
    dev = _color({"whiteTemperature": 4000})
    dev.setErrorStateOnServer("unreachable")

    def _batch(_kv):
        raise AssertionError("the batch call clears the error flag and must not be used")

    dev.updateStatesOnServer = _batch
    _set_white(dev, mock_indigo_base)
    assert dev.errorState == "unreachable"
    assert dev.single_key_calls
    assert all(c["clearErrorState"] is False for c in dev.single_key_calls)
    assert dev.states["whiteLevel"] == 30 and dev.states["redLevel"] == 0


def test_one_failing_echo_channel_does_not_stop_the_others(mock_indigo_base):
    dev = _color({"whiteTemperature": 4000})
    seen = []
    real = dev.updateStateOnServer

    def _single(key, value=None, **kwargs):
        seen.append(key)
        if len(seen) == 1:                 # the FIRST channel written is refused
            raise _Boom("refused")
        real(key, value=value, **kwargs)

    dev.updateStateOnServer = _single
    commands = _set_white(dev, mock_indigo_base)   # must not raise
    assert len(commands) == 2
    assert len(seen) == 4                  # every channel was attempted
    assert [c["key"] for c in dev.single_key_calls] == seen[1:]   # the later ones were written
