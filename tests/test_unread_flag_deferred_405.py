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
    """What a plugin restart leaves: the states persist, a FRESH DeviceSync, nothing read this run.

    Returns the new DeviceSync (the old one is only consulted for what it had read)."""
    for setting in settings_for_type(dev.deviceTypeId):      # never read last run: already "unknown"
        if setting.key in dev.states and not ds.setting_primed(dev.id, setting.key):
            dev.states[setting.key + ".ui"] = "unknown"
    from matter_handlers.registry import HandlerRegistry
    fresh = type(ds)(HandlerRegistry(), ds.logger)
    fresh.rebuild_index()
    assert dev.states["sensitivityLevel.ui"] == "Standard"          # the display it showed before
    return fresh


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
    ds = _restart(ds, dev)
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
    ds = _restart(ds, dev)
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
    ds = _restart(ds, dev)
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
    ds = _restart(ds, dev)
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
    ds = _restart(ds, dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    _start(plugin_cls, ds, dev)
    ds.flush_pending_unread_flags()                          # the first tick starts the clock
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
    monkeypatch.setattr(time, "monotonic", lambda: 10_000.0)
    ds.flush_pending_unread_flags()                          # starts the clock
    monkeypatch.setattr(time, "monotonic", lambda: 20_000.0)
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
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])    # completes; drains the pending set
    assert lock.states["autoRelockTime.ui"] == "unknown"
    assert any(str(sensor.id) in str(c) for c in mock_logger.warning.call_args_list)


def test_a_device_deleted_while_pending_is_tolerated(ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.flag_unread_settings(dev)
    ds._unread_flag_pending.add(987654)                      # an id Indigo no longer has
    ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    assert ds._unread_flag_pending == set()
    assert ds._flagging_open is True
    assert not mock_logger.warning.called                    # a deleted device is silent


def test_a_lookup_failure_for_one_pending_device_warns_names_it_and_flags_the_rest(ds, indigo_env, mock_logger, monkeypatch):
    """A non-KeyError from indigo.devices[...] is "the lookup broke", not "the device is gone"."""
    i, devices = indigo_env
    ds.create_from_raw(OCCUPANCY_SENSITIVITY_NODE, "FP300")
    sensor = devices[ds.lookup(0x2D, 1)]
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")
    lock = devices[ds.lookup(0x39, 1)]
    ds._settings_primed.clear()
    ds._setting_readings = {}
    ds.flag_unread_settings(sensor)
    ds.flag_unread_settings(lock)

    class _Flaky:
        def __getitem__(self, key):
            if key == sensor.id:
                raise RuntimeError("lookup broke")
            return devices[key]

        def __getattr__(self, name):
            return getattr(devices, name)
    monkeypatch.setattr(i, "devices", _Flaky())
    node = copy.deepcopy(LOCK_SETTINGS_NODE)
    del node["attributes"]["1/257/49"]                       # stays unread -> flagged
    ds.reconcile_all([node])                                 # returns normally
    assert lock.states["userCodeTemporaryDisableTime.ui"] == "unknown"
    warned = [str(c) for c in mock_logger.warning.call_args_list]
    assert any(str(sensor.id) in w and "next restarts" in w for w in warned), warned
    assert ds._flagging_open is True


def test_device_started_after_the_reconcile_on_an_unreachable_node_writes_nothing(plugin_cls, ds, indigo_env):
    """Realistic order across a restart: reconcile first, then Indigo starts the device."""
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.reconcile_all([_unavailable()])                       # primes the stored value from the snapshot
    _fatal(dev)
    _start(plugin_cls, ds, dev)
    assert dev.attempts == []
    assert dev.states["sensitivityLevel.ui"] == "Standard"


def test_slow_matter_server_known_trade_off_fallback_then_snapshot_is_two_writes(plugin_cls, ds, indigo_env, monkeypatch):
    """DOCUMENTED LIMIT, not desired behaviour: if matter-server connects later than the
    fallback wait, the fallback has already written "unknown" and the reconcile for an
    unavailable node writes the snapshot value back. Two writes, so lastSuccessfulComm moves.
    Pinned so a change to this trade-off is a decision, not an accident."""
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    _start(plugin_cls, ds, dev)
    ds.flush_pending_unread_flags()
    clock["t"] += _wait(ds) + 1
    ds.flush_pending_unread_flags()
    assert dev.states["sensitivityLevel.ui"] == "unknown"    # write 1
    writes = []
    real = dev.updateStatesOnServer
    dev.updateStatesOnServer = lambda kv: (writes.append(kv), real(kv))[1]
    real_one = dev.updateStateOnServer
    dev.updateStateOnServer = lambda *a, **k: (writes.append(a), real_one(*a, **k))[1]
    ds.reconcile_all([_unavailable()])
    assert writes                                            # write 2: the snapshot value back
    assert dev.states["sensitivityLevel.ui"] == "Standard"


def test_the_flush_does_nothing_while_a_reconcile_is_in_progress(ds, indigo_env, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.flag_unread_settings(dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    ds.flush_pending_unread_flags()
    clock["t"] += _wait(ds) + 100
    ds._reconciling = True
    ds.flush_pending_unread_flags()
    assert ds._flagging_open is False
    assert ds._unread_flag_pending == {dev.id}
    ds._reconciling = False
    ds.flush_pending_unread_flags()
    assert ds._flagging_open is True


def test_reconcile_all_marks_itself_in_progress_and_clears_it_even_on_failure(ds, indigo_env, monkeypatch):
    seen = []
    monkeypatch.setattr(ds, "rebuild_index", lambda: (seen.append(ds._reconciling), (_ for _ in ()).throw(_Boom("x")))[1])
    with pytest.raises(_Boom):
        ds.reconcile_all([copy.deepcopy(OCCUPANCY_SENSITIVITY_NODE)])
    assert seen == [True]
    assert ds._reconciling is False


def test_an_empty_node_list_does_not_open_flagging_but_the_fallback_still_does(ds, indigo_env, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.flag_unread_settings(dev)
    ds.reconcile_all([])                                     # a transient empty get_nodes()
    assert ds._flagging_open is False
    assert ds._unread_flag_pending == {dev.id}
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    ds.flush_pending_unread_flags()
    clock["t"] += _wait(ds) + 1
    ds.flush_pending_unread_flags()
    assert ds._flagging_open is True
    assert dev.states["sensitivityLevel.ui"] == "unknown"


def test_the_fallback_clock_starts_at_the_first_flush_not_at_construction(ds, indigo_env, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.flag_unread_settings(dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    clock["t"] += 100_000                                    # a long, slow startup()
    _fatal(dev)
    ds.flush_pending_unread_flags()                          # first call: starts the clock only
    assert dev.attempts == []
    assert ds._flagging_open is False
    clock["t"] += _wait(ds) - 1
    ds.flush_pending_unread_flags()
    assert ds._flagging_open is False


def test_the_fallback_logs_one_info_line_with_the_device_count(ds, indigo_env, mock_logger, monkeypatch):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    ds.flag_unread_settings(dev)
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    ds.flush_pending_unread_flags()
    clock["t"] += _wait(ds) + 1
    ds.flush_pending_unread_flags()
    ds.flush_pending_unread_flags()                          # open already: silent
    infos = [c for c in mock_logger.info.call_args_list if "no Matter reconcile completed" in str(c)]
    assert len(infos) == 1
    fmt, *args = infos[0][0]
    assert 1 in args and int(_wait(ds)) in args


def test_the_fallback_logs_nothing_when_nothing_is_pending(ds, indigo_env, mock_logger, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    ds.flush_pending_unread_flags()
    clock["t"] += _wait(ds) + 1
    ds.flush_pending_unread_flags()
    assert ds._flagging_open is True
    assert not [c for c in mock_logger.info.call_args_list if "no Matter reconcile completed" in str(c)]


def test_a_stopped_device_is_no_longer_pending_and_is_not_written(plugin_cls, ds, indigo_env):
    _i, devices = indigo_env
    dev = _sensor(ds, devices)
    ds = _restart(ds, dev)
    _start(plugin_cls, ds, dev)
    assert ds._unread_flag_pending == {dev.id}
    plugin_cls.deviceStopComm(SimpleNamespace(device_sync=ds), dev)
    assert ds._unread_flag_pending == set()
    _fatal(dev)
    ds.reconcile_all([_unavailable()])
    assert dev.attempts == []


def test_the_fallback_wait_is_a_minute():
    import device_sync
    assert device_sync.UNREAD_FLAG_WAIT == 60.0


def test_health_tick_drives_the_unread_flag_fallback_even_with_the_runtime_down(plugin_cls):
    """The tick's only production caller: deleting the call left every other test green."""
    called = []
    stub = SimpleNamespace(runtime=SimpleNamespace(is_running=False), logger=SimpleNamespace(warning=lambda *a, **k: None),
                           _flush_unread_flags_tick=lambda: called.append("down"))
    plugin_cls._health_tick(stub)
    assert called == ["down"]
    called.clear()
    stub = SimpleNamespace(runtime=SimpleNamespace(is_running=True), matter=None, export_bridge=None,
                           logger=SimpleNamespace(warning=lambda *a, **k: None),
                           _resubscribe_tick=lambda: None, _port_conflict_tick=lambda: None,
                           _flush_unread_flags_tick=lambda: called.append("up"))
    plugin_cls._health_tick(stub)
    assert called == ["up"]


def test_the_tick_wrapper_calls_the_real_flush(plugin_cls, ds):
    called = []
    ds.flush_pending_unread_flags = lambda: called.append(1)
    plugin_cls._flush_unread_flags_tick(SimpleNamespace(device_sync=ds, logger=ds.logger))
    assert called == [1]


def test_the_tick_wrapper_warns_and_does_not_propagate_a_failure(plugin_cls, ds, mock_logger):
    def boom():
        raise _Boom("flush failed")
    ds.flush_pending_unread_flags = boom
    plugin_cls._flush_unread_flags_tick(SimpleNamespace(device_sync=ds, logger=mock_logger))
    assert mock_logger.warning.called
