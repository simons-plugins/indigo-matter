"""Issue #405: a restart must not move ``lastSuccessfulComm`` on an unreachable device.

Measured on Indigo 2026.1: ANY state write moves it. ``deviceStartComm`` used to flag every
unread setting ``uiValue="unknown"`` at once, and the reconcile that followed wrote the
snapshot value back for a node matter-server reports unavailable: two writes on a device
that was never heard from. Now the flag is deferred until the first reconcile has completed
(then only what is STILL unread is flagged), or until ``UNREAD_FLAG_WAIT`` has passed when
no reconcile ever completes. Writes are made fatal where a test asserts one did not happen.
"""
from __future__ import annotations

import copy
import sys
import time
from types import SimpleNamespace

import pytest

from matter_handlers.settings import settings_for_type
from test_device_sync import indigo_env, ds, OCCUPANCY_SENSITIVITY_NODE, LOCK_SETTINGS_NODE  # noqa: F401
from test_plugin_module import plugin_cls  # noqa: F401
from test_startup_writes_keep_timestamp import _fatal, _Boom

# Writes to a state Devices.xml does not declare fail here as they do on a live server (#391).
pytestmark = pytest.mark.usefixtures("strict_device_states")


def _wait(ds):
    return sys.modules[type(ds).__module__].UNREAD_FLAG_WAIT


def _sensor(ds, devices):
    ds.create_from_raw(OCCUPANCY_SENSITIVITY_NODE, "FP300")
    dev = devices[ds.lookup(0x2D, 1)]
    dev.pluginProps["createdTypeId"] = "matterMotionSensor"
    return dev


def _restart(ds, dev):
    """What a plugin restart leaves: the states persist, nothing is read this run."""
    for setting in settings_for_type(dev.deviceTypeId):      # never read last run: already "unknown"
        if setting.key in dev.states and not ds.setting_primed(dev.id, setting.key):
            dev.states[setting.key + ".ui"] = "unknown"
    ds._settings_primed.clear()
    ds._setting_readings = {}
    ds._flagging_open = False
    ds._unread_flag_pending = set()
    assert dev.states["sensitivityLevel.ui"] == "Standard"          # the display it showed before


def _start(plugin_cls, ds, dev):
    stub = SimpleNamespace(logger=ds.logger, device_sync=ds,
                           _prime_retired_on_time_state=lambda d: None,
                           _prime_absent_node_energy_state=lambda d: None)
    plugin_cls.deviceStartComm(stub, dev)


def _unavailable():
    node = copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)
    node["available"] = False
    return node


def test_unreachable_node_restart_then_reconcile_writes_nothing(plugin_cls, ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    _fatal(dev)                      # any write raises and is recorded
    _start(plugin_cls, ds, dev)
    ds.reconcile_all([_unavailable()])
    assert dev.attempts == []
    assert dev.errorState == "unreachable"
    assert ds.setting_primed(dev.id, "sensitivityLevel")     # the skipped write still counts as read
    assert dev.states["sensitivityLevel.ui"] == "Standard"


def test_device_start_before_any_reconcile_writes_nothing_and_is_pending(plugin_cls, ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    _fatal(dev)
    _start(plugin_cls, ds, dev)
    assert dev.attempts == []
    assert ds._unread_flag_pending == {dev.id}
    assert dev.states["sensitivityLevel.ui"] == "Standard"          # not "unknown"


def test_after_the_first_reconcile_a_still_unread_setting_is_flagged_and_a_read_one_is_not(ds, indigo_env):
    _i, devices = indigo_env
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")
    lock = devices[ds.lookup(0x39, 1)]
    ds._settings_primed.clear()
    ds._setting_readings = {}
    ds._flagging_open = False
    ds.flag_unread_settings(lock)
    assert ds._unread_flag_pending == {lock.id}
    node = copy.deepcopy(LOCK_SETTINGS_NODE)
    del node["attributes"]["1/257/49"]                      # this one the device never reports
    ds.reconcile_all([node])
    assert lock.states["userCodeTemporaryDisableTime.ui"] == "unknown"
    assert lock.states["autoRelockTime.ui"] == "30 seconds"
    assert ds._unread_flag_pending == set()


def test_reachable_node_setting_is_read_and_shown_normally(plugin_cls, ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    dev.states["sensitivityLevel"] = 0
    dev.states["sensitivityLevel.ui"] = "unknown"
    _start(plugin_cls, ds, dev)
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    assert dev.states["sensitivityLevel"] == 1
    assert dev.states["sensitivityLevel.ui"] == "Standard"
    assert ds.setting_primed(dev.id, "sensitivityLevel")


def test_a_pending_device_whose_display_is_already_unknown_is_not_written_again(ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    dev.states["sensitivityLevel.ui"] = "unknown"
    ds.flag_unread_settings(dev)
    _fatal(dev)
    # an unavailable node with an empty snapshot reads nothing: the setting stays unread
    ds.reconcile_all([{"node_id": 0x2D, "available": False, "attributes": {}}])
    assert dev.attempts == []
    assert not ds.setting_primed(dev.id, "sensitivityLevel")


def test_device_start_after_a_completed_reconcile_flags_immediately(plugin_cls, ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    ds._settings_primed.clear()
    ds._setting_readings = {}                                # nothing to re-prime from
    _start(plugin_cls, ds, dev)
    assert dev.states["sensitivityLevel.ui"] == "unknown"
    assert ds._unread_flag_pending == set()


def test_fallback_flags_after_the_wait_when_no_reconcile_completes(plugin_cls, ds, indigo_env, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    ds._created_at = clock["t"]
    _start(plugin_cls, ds, dev)
    clock["t"] += _wait(ds) - 1
    ds.flush_pending_unread_flags()
    assert dev.states["sensitivityLevel.ui"] == "Standard"          # too early: nothing written
    assert ds._unread_flag_pending == {dev.id}
    clock["t"] += 2
    ds.flush_pending_unread_flags()
    assert dev.states["sensitivityLevel.ui"] == "unknown"
    assert ds._unread_flag_pending == set()
    # and a later device start flags at once, as it does after a reconcile
    dev.states["sensitivityLevel.ui"] = "Standard"
    ds._settings_primed.clear()
    ds.flag_unread_settings(dev)
    assert dev.states["sensitivityLevel.ui"] == "unknown"


def test_fallback_does_nothing_once_a_reconcile_has_completed(ds, indigo_env, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    monkeypatch.setattr(time, "monotonic", lambda: ds._created_at + 10_000)
    ds.flush_pending_unread_flags()                          # nothing pending, nothing to do
    assert dev.states["sensitivityLevel.ui"] == "Standard"


def test_one_pending_device_failing_does_not_stop_the_others_and_is_warned(ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    ds.create_from_raw(OCCUPANCY_SENSITIVITY_NODE, "FP300")
    sensor = devices[ds.lookup(0x2D, 1)]
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")
    lock = devices[ds.lookup(0x39, 1)]
    ds._settings_primed.clear()
    ds._setting_readings = {}
    ds._flagging_open = False
    ds.flag_unread_settings(sensor)
    ds.flag_unread_settings(lock)
    assert ds._unread_flag_pending == {sensor.id, lock.id}

    def refuse(_key, *a, **k):
        raise _Boom("refused")
    sensor.updateStateOnServer = refuse
    real = ds._flag_unknown

    def flag(dev, keys):
        if dev.id == sensor.id:
            raise _Boom("flag failed")
        real(dev, keys)
    ds._flag_unknown = flag
    ds.reconcile_all([])                                     # completes; drains the pending set
    assert lock.states["autoRelockTime.ui"] == "unknown"
    assert any(str(sensor.id) in str(c) for c in mock_logger.warning.call_args_list)


def test_a_device_deleted_while_pending_is_tolerated(ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    _restart(ds, dev)
    ds.flag_unread_settings(dev)
    ds._unread_flag_pending.add(987654)                      # an id Indigo no longer has
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    assert ds._unread_flag_pending == set()
    assert ds._flagging_open is True
