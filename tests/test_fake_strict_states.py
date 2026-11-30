"""The stand-in ``FakeDev`` can refuse writes to states Devices.xml does not declare (#391).

Real Indigo rejects such a write; a permissive stand-in let a typo'd state id pass the
whole suite. Strictness is opt-in per test module (the ``strict_device_states`` fixture);
these tests pin the stand-in itself, in both modes.
"""
from __future__ import annotations

import pytest

from indigo_fakes import FakeDev, declared_state_ids


def _dev(type_id="matterRelay", props=None, states=None):
    return FakeDev(1, "Thing", type_id, props or {}, states)


@pytest.fixture
def clean_violations(monkeypatch):
    monkeypatch.setattr(FakeDev, "strict_violations", [])


# --- default mode is unchanged ----------------------------------------------------
def test_default_mode_still_accepts_any_key():
    assert FakeDev.strict_states is False
    dev = _dev()
    dev.updateStateOnServer("notAState", 1)
    dev.updateStatesOnServer([{"key": "alsoNot", "value": 2}])
    assert dev.states["notAState"] == 1 and dev.states["alsoNot"] == 2
    assert FakeDev.strict_violations == []


# --- strict mode ----------------------------------------------------------------------
def test_strict_single_key_write_to_an_undeclared_state_raises_and_writes_nothing(
        strict_device_states):
    dev = _dev()
    with pytest.raises(ValueError, match="notAState"):
        dev.updateStateOnServer("notAState", 1)
    assert "notAState" not in dev.states
    FakeDev.strict_violations.clear()


def test_strict_batch_with_one_bad_key_applies_none_of_it(strict_device_states):
    dev = _dev()
    with pytest.raises(ValueError, match="typo"):
        dev.updateStatesOnServer([{"key": "onOffState", "value": True}, {"key": "typo", "value": 1}])
    assert "onOffState" not in dev.states
    FakeDev.strict_violations.clear()


@pytest.mark.parametrize("type_id, key", [
    ("matterRelay", "startUpOnOff"),            # declared in Devices.xml
    ("matterRelay", "settingsError"),
    ("matterLock", "lockState"),
    ("matterNode", "threadRole"),
    ("matterRelay", "onOffState"),              # native: relay
    ("matterDimmer", "brightnessLevel"),        # native: dimmer
    ("matterThermostat", "setpointHeat"),       # native: thermostat
])
def test_strict_declared_and_native_states_pass(strict_device_states, type_id, key):
    dev = _dev(type_id)
    dev.updateStateOnServer(key, 1)
    dev.updateStatesOnServer([{"key": key, "value": 2}])
    assert dev.states[key] == 2 and FakeDev.strict_violations == []


def test_strict_sensor_natives_need_their_supports_props(strict_device_states):
    plain = _dev("matterTemperatureSensor")
    for key in ("sensorValue", "onOffState"):
        with pytest.raises(ValueError, match=key):
            plain.updateStateOnServer(key, 1)
    FakeDev.strict_violations.clear()
    dev = _dev("matterContactSensor", {"SupportsOnState": True})
    dev.updateStateOnServer("onOffState", 1)
    with pytest.raises(ValueError, match="sensorValue"):
        dev.updateStateOnServer("sensorValue", 1)
    FakeDev.strict_violations.clear()
    _dev("matterTemperatureSensor", {"SupportsSensorValue": True}).updateStateOnServer("sensorValue", 21.5)


def test_strict_a_state_declared_in_devices_xml_needs_no_supports_prop(strict_device_states):
    # the air quality sensor declares sensorValue itself, with both Supports* props False
    _dev("matterAirQualitySensor", {"SupportsSensorValue": False}).updateStateOnServer("sensorValue", 1)


def test_strict_a_seeded_state_that_is_not_declared_fails_at_construction(strict_device_states):
    with pytest.raises(ValueError, match="seeded state.*typo"):
        _dev("matterRelay", states={"typo": 1})
    with pytest.raises(ValueError, match="seeded state.*typo"):
        _dev("matterRelay", states={"typo.ui": "x"})
    _dev("matterRelay", states={"onTime": 0, "onTime.ui": "x"})         # declared: fine


def test_strict_holding_a_state_does_not_declare_it(strict_device_states):
    dev = _dev()
    dev.states["setLater"] = 1                  # set directly: must not whitelist itself
    with pytest.raises(ValueError, match="setLater"):
        dev.updateStateOnServer("setLater", 2)
    FakeDev.strict_violations.clear()


def test_strict_a_derived_built_in_stays_writable_after_its_prop_is_dropped(strict_device_states):
    # Indigo derives these at creation and caches them (a pre-#56 device, rewound by a test)
    dev = _dev("matterTemperatureSensor", {"SupportsSensorValue": True})
    dev.pluginProps = {}
    dev.updateStateOnServer("sensorValue", 3)


def test_strict_a_ui_key_is_only_exempt_when_its_state_is_allowed(strict_device_states):
    dev = _dev()
    dev.updateStateOnServer("onTime", 1, uiValue="x")                   # onTime.ui via uiValue: fine
    with pytest.raises(ValueError, match=r"typo\.ui"):
        dev.updateStateOnServer("typo.ui", "x")
    FakeDev.strict_violations.clear()


def test_the_hand_kept_seed_tables_only_name_declared_states():
    """Not strict-gated: the lists are checked against Devices.xml itself, so a state removed
    from the XML cannot be hidden by a stale seed."""
    from indigo_fakes import (_SETTINGS_ERROR_TYPES, _STATIC_DEVICE_TYPE_STATES, declared_state_ids)
    for type_id, ids in _STATIC_DEVICE_TYPE_STATES.items():
        assert declared_state_ids(type_id) is not None, type_id
        assert set(ids) <= declared_state_ids(type_id)[1], (type_id, set(ids) - declared_state_ids(type_id)[1])
    for type_id in _SETTINGS_ERROR_TYPES:
        assert "settingsError" in declared_state_ids(type_id)[1], type_id


def test_a_stale_hand_seed_fails_loudly_at_construction(strict_device_states, monkeypatch):
    import indigo_fakes
    monkeypatch.setitem(indigo_fakes._STATIC_DEVICE_TYPE_STATES, "matterRelay", {"startUpOnOff", "removedState"})
    with pytest.raises(ValueError, match="removedState"):
        _dev("matterRelay")


def test_the_fixture_fails_a_test_that_leaves_a_refusal_behind(monkeypatch):
    """Drives the fixture by hand: deleting its teardown assertion must turn this red."""
    import conftest
    fixture = conftest.strict_device_states
    raw = getattr(fixture, "_get_wrapped_function", lambda: fixture)()
    gen = raw(monkeypatch)
    next(gen)
    assert FakeDev.strict_states is True
    with pytest.raises(ValueError):
        _dev().updateStateOnServer("typo", 1)           # refused and recorded, not cleared
    with pytest.raises(AssertionError, match="writes to undeclared states"):
        next(gen)
    monkeypatch.undo()


def test_the_fixture_passes_a_test_that_cleared_its_deliberate_refusal(monkeypatch):
    import conftest
    fixture = conftest.strict_device_states
    gen = getattr(fixture, "_get_wrapped_function", lambda: fixture)()(monkeypatch)
    next(gen)
    with pytest.raises(ValueError):
        _dev().updateStateOnServer("typo", 1)
    FakeDev.strict_violations.clear()
    with pytest.raises(StopIteration):
        next(gen)
    monkeypatch.undo()


def test_strict_colour_states_need_the_supports_props(strict_device_states):
    plain = _dev("matterColorDimmer")
    with pytest.raises(ValueError, match="redLevel"):
        plain.updateStateOnServer("redLevel", 10)
    FakeDev.strict_violations.clear()
    colour = _dev("matterColorDimmer", {"SupportsColor": True, "SupportsWhite": True,
                                        "SupportsWhiteTemperature": True})
    for key in ("redLevel", "greenLevel", "blueLevel", "whiteLevel", "whiteTemperature"):
        colour.updateStateOnServer(key, 1)


def test_strict_state_declared_for_another_type_is_refused(strict_device_states):
    with pytest.raises(ValueError, match="lockState"):
        _dev("matterRelay").updateStateOnServer("lockState", "locked")
    FakeDev.strict_violations.clear()


def test_strict_a_device_type_missing_from_devices_xml_is_refused_not_waved_through(
        strict_device_states):
    with pytest.raises(ValueError, match="not in Devices.xml"):
        _dev("matterNoSuchType").updateStateOnServer("anything", 1)
    FakeDev.strict_violations.clear()


def test_strict_refusals_are_recorded_even_when_the_caller_swallows_them(
        strict_device_states, mock_indigo_base):
    """device_sync logs-and-continues over a refused single-key write; the record is what
    keeps such a test from passing silently (the fixture asserts it is empty at teardown)."""
    import logging
    from device_sync import DeviceSync

    ds = DeviceSync.__new__(DeviceSync)
    ds.logger = logging.getLogger("t391")
    dev = _dev()
    failed = ds._write_keeping_error(dev, [{"key": "typo", "value": 1}])
    assert failed == {"typo"}
    assert len(FakeDev.strict_violations) == 1
    FakeDev.strict_violations.clear()


# --- the batch write: measured on Indigo 2026.1, last open question of #391 ----------------
def test_batch_write_always_clears_the_error_flag_and_ignores_a_per_item_flag():
    dev = _dev()
    dev.setErrorStateOnServer("unreachable")
    dev.updateStatesOnServer([{"key": "onOffState", "value": True, "clearErrorState": False}])
    assert dev.errorState == "" and dev.error is None


def test_single_key_write_can_keep_the_error_flag():
    dev = _dev()
    dev.setErrorStateOnServer("unreachable")
    dev.updateStateOnServer("onOffState", True, clearErrorState=False)
    assert dev.errorState == "unreachable"


# --- the declarations come from the real Devices.xml ------------------------------------
def test_declared_ids_are_read_from_the_real_devices_xml():
    kind, ids = declared_state_ids("matterLock")
    assert kind == "relay" and {"lockState", "autoRelockTime", "settingsError"} <= ids
    assert declared_state_ids("nope") is None
