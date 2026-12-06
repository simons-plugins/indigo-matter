"""Issue #441 — the power-restore settings for lights, and "previous" (null) as a writable choice.

Three things land together:

* ``StartUpCurrentLevel`` (a percentage) and ``StartUpColorTemperatureMireds`` (kelvin) as
  registry settings, each shown as a Mode menu ("previous" / "a set value") plus a typed value;
* null is WRITABLE, encoded everywhere inside the plugin as the setting's ``null_state`` and
  translated to a wire ``None`` in exactly one place (``apply_setting``);
* display units (percent, kelvin) convert to the wire only in ``apply_setting`` and in the
  handler turning a report into a state.

Phrased adversarially, per the workspace's degradation-path rule: not "does it find X" but
"when could this return nothing, or succeed, and be wrong".
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
from types import SimpleNamespace

import pytest

import device_settings
import protocol
from device_settings import (
    BLANK_VALUE, MODE_PREVIOUS, MODE_UNREAD, MODE_VALUE, PlannedWrite, apply_setting,
    config_ui_values, mode_field, mode_rows, offered_settings, planned_writes, seed_values,
    validate_settings,
)
from matter_handlers import level_control
from matter_handlers.color_control import ColorControlHandler
from matter_handlers.level_control import LevelControlHandler
from matter_handlers.settings import (
    ATTR_COLOR_TEMP_PHYSICAL_MAX_MIREDS, ATTR_COLOR_TEMP_PHYSICAL_MIN_MIREDS, NO_ANSWER,
    Bounds, KelvinFromMiredLimits, coerce_value, limit_attributes, pct_to_wire_level,
    settings_for_type, verify_write, wire_level_to_pct,
)
from matter_handlers.settings import CLUSTER_COLOR_CONTROL
from mired_units import kelvin_to_mireds, mireds_to_kelvin
from protocol import MatterEvent

from test_device_sync import (  # noqa: F401  (fixtures and node fixtures)
    indigo_env, ds, plugin_cls, LIGHTING_DIMMER_NODE, LIGHTING_COLOR_DIMMER_NODE,
)
from test_review_pass3 import _Matter, _run_apply
from test_unread_settings import _stub, _open, _rows

pytestmark = pytest.mark.usefixtures("strict_device_states")

DIMMER = "matterDimmer"
COLOR = "matterColorDimmer"
LEVEL = next(s for s in settings_for_type(DIMMER) if s.key == "startUpCurrentLevel")
TEMP = next(s for s in settings_for_type(COLOR) if s.key == "startUpColorTemperature")
STARTUP = next(s for s in settings_for_type("matterRelay") if s.key == "startUpOnOff")

#: A colour lamp's physical limits as the node cache holds them (0x400B / 0x400C).
LIMITS = {(CLUSTER_COLOR_CONTROL, ATTR_COLOR_TEMP_PHYSICAL_MIN_MIREDS): 153,
          (CLUSTER_COLOR_CONTROL, ATTR_COLOR_TEMP_PHYSICAL_MAX_MIREDS): 500}


def _limits(table=None):
    table = LIMITS if table is None else table
    return lambda cluster, attribute: table.get((cluster, attribute))


#: AttributeLists as a lamp reports them: it implements both start-up attributes.
_LISTS = {0x0006: [0, 0x4003, 65528, 65529, 65531, 65532, 65533],
          0x0008: [0, 0x4000, 65528, 65529, 65531, 65532, 65533],
          0x0300: [0, 7, 0x400B, 0x400C, 0x4010, 65528, 65529, 65531, 65532, 65533]}


def _lists(table=None):
    table = _LISTS if table is None else table
    return lambda cluster: table.get(cluster)


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(_delay):
    return None


class _Client:
    """matter-server double: records writes; ``reads`` is the read-back; errors are per call."""

    def __init__(self, reads=None, write_result=None, write_error=None, read_error=None):
        self.writes, self.reads = [], reads
        self.write_result, self.write_error, self.read_error = write_result, write_error, read_error

    async def write(self, write, timeout=None):
        self.writes.append(write)
        if self.write_error is not None:
            raise self.write_error
        return self.write_result if self.write_result is not None else [{"Status": 0}]

    async def read(self, node_id, endpoint, cluster, attribute, timeout=None):
        if self.read_error is not None:
            raise self.read_error
        return self.reads


def _apply(setting, value, previous=None, **client_kw):
    client = _Client(**client_kw)
    observed, causes = [], []
    ok, message = _run(apply_setting(client, 0x48, 1, PlannedWrite(setting, value, previous),
                                     sleep=_no_sleep, on_observed=observed.append,
                                     on_cause=causes.append))
    return client, ok, message, observed, causes


# ---------------------------------------------------------------------------
# The registry: percent <-> wire level
# ---------------------------------------------------------------------------

def test_every_percent_survives_percent_to_wire_to_percent():
    for pct in range(1, 101):
        wire = pct_to_wire_level(pct)
        assert 1 <= wire <= 254, pct
        assert wire_level_to_pct(wire) == pct, f"{pct}% -> wire {wire} -> {wire_level_to_pct(wire)}%"


@pytest.mark.parametrize("wire", [0, 1, 2])
def test_the_specs_minimum_level_and_the_levels_that_round_to_zero_read_as_one_percent(wire):
    assert wire_level_to_pct(wire) == 1


def test_a_percentage_is_never_written_as_wire_zero_or_above_254():
    assert min(pct_to_wire_level(p) for p in range(1, 101)) >= 1
    assert pct_to_wire_level(100) == 254
    assert pct_to_wire_level(0) == 1 and pct_to_wire_level(1000) == 254   # clamped, never 0 or 255
    assert wire_level_to_pct(254) == 100 and wire_level_to_pct(255) == 100


def test_the_settings_percent_arithmetic_is_pinned_equal_to_the_level_handlers():
    """settings.py cannot import the handler (the handlers import it), so the arithmetic is
    duplicated and held together here."""
    for pct in range(1, 101):
        assert pct_to_wire_level(pct) == level_control.pct_to_level(pct)
    for wire in range(3, 255):
        assert wire_level_to_pct(wire) == level_control.level_to_pct(wire)


# ---------------------------------------------------------------------------
# The registry: kelvin bounds from the device's own mired limits
# ---------------------------------------------------------------------------

def test_kelvin_bounds_are_the_devices_mired_limits_converted_inward():
    bounds = KelvinFromMiredLimits(0x400B, 0x400C).resolve(0x0300, _limits())
    assert bounds == Bounds(2000, 6535)       # ceil(1e6/500), floor(1e6/153)


@pytest.mark.parametrize("low,high", [(153, 500), (100, 1000), (250, 454), (153, 370), (1, 65279),
                                      (200, 201), (367, 370), (454, 454 + 1)])
def test_every_kelvin_in_the_range_maps_inside_the_devices_own_mired_range(low, high):
    """The inward rounding: no kelvin the dialog accepts converts to a mired value the device
    would reject."""
    bounds = KelvinFromMiredLimits(0x400B, 0x400C).resolve(
        0x0300, _limits({(0x0300, 0x400B): low, (0x0300, 0x400C): high}))
    if bounds is None:
        return          # a range too narrow to hold one whole kelvin is "not offered", asserted below
    for kelvin in range(bounds.minimum, min(bounds.maximum, bounds.minimum + 20000) + 1):
        assert low <= kelvin_to_mireds(kelvin) <= high, kelvin
    assert low <= kelvin_to_mireds(bounds.maximum) <= high
    # ...and not rounded further inward than needed: one kelvin beyond either end is, exactly,
    # outside the range (compared unrounded, since rounding can pull 1999 K back to 500 mireds)
    assert bounds.minimum - 1 < 1 or 1_000_000 / (bounds.minimum - 1) > high
    assert 1_000_000 / (bounds.maximum + 1) < low


@pytest.mark.parametrize("table", [
    {},                                                                   # neither limit known
    {(0x0300, 0x400B): 153},                                              # max missing
    {(0x0300, 0x400C): 500},                                              # min missing
    {(0x0300, 0x400B): None, (0x0300, 0x400C): 500},
    {(0x0300, 0x400B): "warm", (0x0300, 0x400C): 500},                    # not numeric
    {(0x0300, 0x400B): 153, (0x0300, 0x400C): [500]},
    {(0x0300, 0x400B): 0, (0x0300, 0x400C): 500},                         # zero
    {(0x0300, 0x400B): 153, (0x0300, 0x400C): 0},
    {(0x0300, 0x400B): -153, (0x0300, 0x400C): 500},                      # negative
    {(0x0300, 0x400B): True, (0x0300, 0x400C): 500},                      # a bool is not a limit
    {(0x0300, 0x400B): 153.5, (0x0300, 0x400C): 500},                     # not whole
    {(0x0300, 0x400B): 500, (0x0300, 0x400C): 153},                       # min > max
    {(0x0300, 0x400B): 300, (0x0300, 0x400C): 300},                       # no whole kelvin inside
])
def test_unusable_physical_limits_mean_the_setting_is_not_offered(table):
    assert KelvinFromMiredLimits(0x400B, 0x400C).resolve(0x0300, _limits(table)) is None
    skipped = []
    offered = offered_settings(COLOR, _limits(table), _lists(), True,
                               lambda setting, reason: skipped.append((setting.key, reason)))
    assert "startUpColorTemperature" not in [o.setting.key for o in offered]
    reason = dict(skipped)["startUpColorTemperature"]
    assert "could not be determined" in reason


def test_the_temperature_setting_is_withheld_when_the_attribute_list_is_unknown_even_with_limits():
    """Deliberate (ADR-0003): the physical limits exist on EVERY colour-temperature light, so
    they are not evidence this lamp implements the start-up attribute."""
    offered = offered_settings(COLOR, _limits(), _lists({}), True)
    assert "startUpColorTemperature" not in [o.setting.key for o in offered]
    offered = offered_settings(COLOR, _limits(), _lists({0x0300: [0, 7, 0x400B, 0x400C]}), True)
    assert "startUpColorTemperature" not in [o.setting.key for o in offered]       # list says no
    offered = offered_settings(COLOR, _limits(), _lists(), True)
    assert "startUpColorTemperature" in [o.setting.key for o in offered]


def test_the_level_setting_is_gated_on_the_attribute_list_and_not_offered_to_a_plain_relay():
    assert "startUpCurrentLevel" not in [o.setting.key for o in offered_settings(
        DIMMER, _limits(), _lists({0x0008: [0, 65528]}), True)]
    assert "startUpCurrentLevel" not in [o.setting.key for o in offered_settings(
        DIMMER, _limits(), _lists({}), True)]
    assert "startUpCurrentLevel" in [o.setting.key for o in offered_settings(
        DIMMER, _limits(), _lists(), True)]
    assert all(s.key != "startUpCurrentLevel" for s in settings_for_type("matterRelay"))
    assert all(s.key != "startUpColorTemperature" for s in settings_for_type(DIMMER))


def test_the_limits_cache_keeps_both_physical_limits_of_a_colour_lamp(ds, indigo_env):
    assert limit_attributes(TEMP.bounds) == (0x400B, 0x400C)
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    assert ds.setting_limits(nid, 1, 0x0300, 0x400B) == 153
    assert ds.setting_limits(nid, 1, 0x0300, 0x400C) == 500
    # and the dialog's own lookup chain resolves the kelvin range from them
    offered = offered_settings(COLOR, lambda c, a: ds.setting_limits(nid, 1, c, a),
                               lambda c: ds.attribute_list(nid, 1, c), True)
    assert {o.setting.key: o.bounds for o in offered}["startUpColorTemperature"] == Bounds(2000, 6535)


# ---------------------------------------------------------------------------
# verify_write / apply_setting: null is writable, and nothing raises
# ---------------------------------------------------------------------------

def test_a_null_write_puts_none_on_the_wire_and_succeeds_when_the_device_reads_back_null():
    client, ok, message, observed, causes = _apply(LEVEL, LEVEL.null_state, previous=50, reads=None)
    assert [(w.cluster, w.attribute, w.value) for w in client.writes] == [(0x0008, 0x4000, None)]
    assert ok is True and "previous brightness" in message
    assert observed == [None] and causes == []


def test_a_null_write_on_startuponoff_is_none_on_the_wire_too():
    client, ok, _message, _observed, _causes = _apply(STARTUP, 255, previous=1, reads=None)
    assert [(w.attribute, w.value) for w in client.writes] == [(0x4003, None)]
    assert ok is True


def test_a_null_write_whose_read_back_is_a_number_is_a_failure_that_names_what_the_device_holds():
    client, ok, message, observed, causes = _apply(LEVEL, LEVEL.null_state, previous=50,
                                                   reads=pct_to_wire_level(40))
    assert ok is False
    assert "NOT applied" in message and "still reports 40%" in message
    assert "asked for previous brightness" in message
    assert "no value" in message                       # says what to suspect: a no-value write
    assert "unreadable" not in message and "could not be confirmed" not in message
    assert observed == [40]                            # the DISPLAY value, for the state
    assert causes == ["the device ignored the change (still 40%)"]


def test_a_numeric_write_whose_read_back_is_null_is_still_the_failure_it_was():
    client, ok, message, observed, causes = _apply(LEVEL, 60, previous=None, reads=None)
    assert [(w.value) for w in client.writes] == [pct_to_wire_level(60)]
    assert ok is False and "NOT applied" in message and "previous brightness" in message
    assert observed == [None]
    assert causes == ["the device answered with no value after 60%"]


def test_a_write_the_device_never_confirms_is_unconfirmed_not_success_even_for_null():
    for intended in (LEVEL.null_state, 60):
        _client, ok, message, observed, causes = _apply(
            LEVEL, intended, read_error=TimeoutError("sleepy"))
        assert ok is False
        assert "could not be confirmed" in message and "read-back failed" in message
        assert observed == []                          # NO_ANSWER is not None: nothing is recorded
        assert causes and "did not confirm" in causes[0]


def test_a_refused_null_write_is_worded_as_a_refusal_and_reports_what_the_device_holds():
    _client, ok, message, _observed, causes = _apply(
        LEVEL, LEVEL.null_state, previous=50, reads=pct_to_wire_level(50),
        write_result=[{"Status": 136}])
    assert ok is False
    assert "the device refused the write" in message and "Status 136" in message
    assert "still reports 50%" in message and "previous brightness" in message
    assert causes == ["the device rejected previous brightness (Status 136)"]


def test_a_null_write_matter_server_rejects_outright_reads_as_a_refusal_not_an_unreadable_answer():
    _client, ok, message, _observed, causes = _apply(
        LEVEL, LEVEL.null_state, previous=50, reads=pct_to_wire_level(50),
        write_error=RuntimeError("invalid value"))
    assert ok is False
    assert "refused the value: invalid value" in message and "previous brightness" in message
    assert causes == ["the device rejected previous brightness"]


def test_a_lossy_kelvin_round_trip_never_makes_a_landed_write_look_like_a_mismatch():
    assert mireds_to_kelvin(kelvin_to_mireds(2700)) == 2703        # the premise: it IS lossy
    client, ok, message, observed, causes = _apply(TEMP, 2700, previous=None,
                                                   reads=kelvin_to_mireds(2700))
    assert [w.value for w in client.writes] == [370]
    assert ok is True and message == "White temperature after a power cut is now 2700 K."
    assert observed == [2700], "the typed value, not the 2703 K the mired value maps back to"
    assert causes == []


def test_a_kelvin_write_the_device_clamped_is_a_failure_in_kelvin():
    _client, ok, message, observed, _causes = _apply(TEMP, 2700, reads=400)
    assert ok is False and observed == [2500]
    assert "still reports 2500 K" in message and "asked for 2700 K" in message


@pytest.mark.parametrize("setting", [LEVEL, TEMP, STARTUP])
@pytest.mark.parametrize("intent", ["number", "null"])
@pytest.mark.parametrize("answer", ["number", "other number", "none", "no answer", "garbage", "list",
                                    "huge", "inf", "bool"])
def test_no_combination_of_intent_and_read_back_raises_or_calls_a_null_write_unreadable(
        setting, intent, answer):
    """The whole matrix {number, null} x {number, None, NO_ANSWER, garbage}."""
    intended = setting.null_state if intent == "null" else {LEVEL: 60, TEMP: 2700, STARTUP: 1}[setting]
    wire_intended = setting.wire_value(intended)
    reads, kwargs = {
        "number": (wire_intended if wire_intended is not None else 100, {}), "other number": (3, {}), "none": (None, {}),
        "no answer": (None, {"read_error": TimeoutError("x")}), "garbage": ("abc", {}),
        "list": ([1], {}), "huge": (10 ** 40, {}), "inf": (float("inf"), {}), "bool": (True, {}),
    }[answer]
    _client, ok, message, observed, causes = _apply(setting, intended, reads=reads, **kwargs)
    assert isinstance(ok, bool) and isinstance(message, str) and message
    # the one success for a null intent is a null read-back; for a number, the number sent
    holds_what_was_sent = (intent == "number" and wire_intended is not None
                           and (answer == "number" or (answer == "bool" and wire_intended == 1)))
    assert ok == ((intent == "null" and answer == "none") or holds_what_was_sent), (
        intent, answer, message)
    if intent == "null" and answer == "none":
        assert causes == [] and observed == [None]
    if ok is False:
        assert causes, "a failure always records its cause"
        assert ";" not in causes[0] and "\n" not in causes[0]


def test_verify_write_for_the_null_intent_is_in_display_units_and_honest_about_garbage():
    assert verify_write(LEVEL, 255, None) == (True, "")
    assert verify_write(LEVEL, 255, 60)[0] is False
    assert verify_write(LEVEL, 255, 255)[0] is False, "a held number is never 'null' even if it equals the encoding"
    assert verify_write(LEVEL, 255, NO_ANSWER)[0] is False
    assert "not a value" in verify_write(LEVEL, 255, "abc")[1]
    assert verify_write(LEVEL, 255, float("inf"))[0] is False
    # a setting that is not null_writable: 255 is just a number that failed to match
    plain = dataclasses.replace(LEVEL, null_writable=False)
    assert verify_write(plain, 255, None)[0] is False


# ---------------------------------------------------------------------------
# The dialog: seeding, saving untouched, and every transition
# ---------------------------------------------------------------------------

def _seed(state_level, state_temp, primed=True, lists=None, limits=None):
    states = {"startUpOnOff": 1, "startUpCurrentLevel": state_level, "startUpColorTemperature": state_temp}
    return config_ui_values(COLOR, states, _limits() if limits is None else limits,
                            attribute_list=_lists() if lists is None else lists,
                            primed=(lambda key: True) if primed else (lambda key: False))


def _plans(values, seeds, states=None, primed=True):
    return planned_writes(COLOR, values, states or {"startUpOnOff": 1, "startUpCurrentLevel": 50,
                                                    "startUpColorTemperature": 2700},
                          _limits(), _lists(), True,
                          primed=(lambda key: True) if primed else (lambda key: False), seeds=seeds)


@pytest.mark.parametrize("state,mode,text", [
    (50, MODE_VALUE, "50"),
    (255, MODE_PREVIOUS, ""),
    (1, MODE_VALUE, "1"),
    (None, MODE_UNREAD, ""),
])
def test_the_level_field_is_seeded_from_its_state(state, mode, text):
    values = _seed(state, 2700)
    assert (values["startUpCurrentLevelMode"], values["startUpCurrentLevel"]) == (mode, text)
    assert values["hasStartUpCurrentLevel"] == "yes"
    assert values["startUpCurrentLevelRange"] == "1-100%"


@pytest.mark.parametrize("state,mode,text", [
    (2700, MODE_VALUE, "2700"),
    (65535, MODE_PREVIOUS, ""),
    (9000, MODE_VALUE, "9000"),         # a number outside the lamp's range is still a value shown
    (None, MODE_UNREAD, ""),
])
def test_the_temperature_field_is_seeded_from_its_state(state, mode, text):
    values = _seed(50, state)
    assert (values["startUpColorTemperatureMode"], values["startUpColorTemperature"]) == (mode, text)
    assert values["startUpColorTemperatureRange"] == "2000-6535 K"


def test_an_unread_setting_seeds_the_not_read_mode_even_when_its_state_holds_indigos_default_zero():
    values = _seed(0, 0, primed=False)
    for key in ("startUpCurrentLevel", "startUpColorTemperature"):
        assert (values[f"{key}Mode"], values[key]) == (MODE_UNREAD, "")


def test_a_setting_that_is_not_offered_is_seeded_with_a_mode_that_hides_its_typed_field():
    values = _seed(50, 2700, lists=_lists({0x0006: _LISTS[0x0006], 0x0008: _LISTS[0x0008], 0x0300: [0, 7]}))
    assert values["hasStartUpColorTemperature"] == "no"
    assert values["startUpColorTemperatureMode"] == MODE_UNREAD
    assert values["startUpColorTemperature"] == "" and "startUpColorTemperatureRange" not in values
    # the typed field binds to Mode == "value" (a CONTAINS match): no other mode contains it
    assert MODE_VALUE not in (MODE_UNREAD, MODE_PREVIOUS)
    assert not any(MODE_VALUE in other for other in (MODE_UNREAD, MODE_PREVIOUS))
    assert not any(other in MODE_VALUE for other in (MODE_UNREAD, MODE_PREVIOUS))


@pytest.mark.parametrize("state", [50, 255, None, 1])
@pytest.mark.parametrize("temp_state", [2700, 65535, None, 9000])
@pytest.mark.parametrize("primed", [True, False])
def test_saving_an_untouched_dialog_plans_nothing_and_validates_clean_in_every_state(
        state, temp_state, primed):
    values = _seed(state, temp_state, primed=primed)
    seeds = seed_values(COLOR, values)
    states = {"startUpOnOff": 1, "startUpCurrentLevel": state or 0, "startUpColorTemperature": temp_state or 0}
    assert _plans(values, seeds, states, primed) == []
    assert validate_settings(COLOR, values, _limits(), _lists(), True, states=states,
                             primed=lambda key: primed, seeds=seeds) == {}
    # and with no remembered seed at all, judged against the held state
    assert validate_settings(COLOR, values, _limits(), _lists(), True, states=states,
                             primed=lambda key: primed) == {}


def test_an_untouched_dialog_holding_an_out_of_range_reading_is_never_rejected():
    """A lamp reporting a temperature outside what it says it supports must not block a Save
    that changes something else."""
    values = _seed(50, 9000)
    seeds = seed_values(COLOR, values)
    assert validate_settings(COLOR, values, _limits(), _lists(), True, seeds=seeds) == {}
    assert _plans(values, seeds) == []


def _edited(values, **fields):
    out = dict(values)
    out.update(fields)
    return out


@pytest.mark.parametrize("from_state,to_fields,expected", [
    (255, {"startUpCurrentLevelMode": MODE_VALUE, "startUpCurrentLevel": "30"}, 30),       # previous -> value
    (50, {"startUpCurrentLevelMode": MODE_PREVIOUS}, 255),                                  # value -> previous
    (50, {"startUpCurrentLevel": "30"}, 30),                                               # value -> other value
    (None, {"startUpCurrentLevelMode": MODE_PREVIOUS}, 255),                               # unread -> previous
    (None, {"startUpCurrentLevelMode": MODE_VALUE, "startUpCurrentLevel": "100"}, 100),    # unread -> value
])
def test_each_transition_plans_exactly_one_write_with_the_right_value(from_state, to_fields, expected):
    values = _seed(from_state, 2700)
    seeds = seed_values(COLOR, values)
    chosen = _edited(values, **to_fields)
    assert validate_settings(COLOR, chosen, _limits(), _lists(), True, seeds=seeds) == {}
    plans = _plans(chosen, seeds)
    assert [(p.setting.key, p.value) for p in plans] == [("startUpCurrentLevel", expected)]


def test_the_temperature_transitions_plan_in_kelvin_with_the_null_as_its_encoding():
    values = _seed(50, 2700)
    seeds = seed_values(COLOR, values)
    plans = _plans(_edited(values, startUpColorTemperature="3000"), seeds)
    assert [(p.setting.key, p.value) for p in plans] == [("startUpColorTemperature", 3000)]
    plans = _plans(_edited(values, startUpColorTemperatureMode=MODE_PREVIOUS), seeds)
    assert [(p.setting.key, p.value) for p in plans] == [("startUpColorTemperature", 65535)]
    assert plans[0].setting.wire_value(plans[0].value) is None


def test_choosing_previous_on_a_device_that_already_holds_null_plans_nothing():
    values = _seed(255, 65535)
    seeds = seed_values(COLOR, values)
    assert _plans(_edited(values, startUpCurrentLevelMode=MODE_PREVIOUS), seeds) == []


@pytest.mark.parametrize("text,fragment", [
    ("", "Enter a value"),
    ("   ", "Enter a value"),
    ("abc", "whole number"),
    ("12.5", "whole number"),
    ("0", "between 1 and 100%"),
    ("101", "between 1 and 100%"),
    ("-3", "between 1 and 100%"),
    ("255", "between 1 and 100%"),          # typed null is never "previous": it is out of range
])
def test_a_set_value_with_blank_invalid_or_out_of_range_text_is_an_error_on_the_text_field(text, fragment):
    values = _seed(255, 2700)
    seeds = seed_values(COLOR, values)
    chosen = _edited(values, startUpCurrentLevelMode=MODE_VALUE, startUpCurrentLevel=text)
    errors = validate_settings(COLOR, chosen, _limits(), _lists(), True, seeds=seeds)
    assert list(errors) == ["startUpCurrentLevel"] and fragment in errors["startUpCurrentLevel"]
    assert BLANK_VALUE not in errors["startUpCurrentLevel"]
    assert _plans(chosen, seeds) == [], "validate refused it; planning never sends it"


def test_a_typed_65535_kelvin_is_out_of_range_not_a_null_write():
    values = _seed(50, 2700)
    seeds = seed_values(COLOR, values)
    chosen = _edited(values, startUpColorTemperature="65535")
    errors = validate_settings(COLOR, chosen, _limits(), _lists(), True, seeds=seeds)
    assert "between 2000 and 6535 K" in errors["startUpColorTemperature"]
    assert _plans(chosen, seeds) == []


def test_previous_mode_ignores_whatever_is_in_the_hidden_text_field():
    values = _seed(50, 2700)
    seeds = seed_values(COLOR, values)
    chosen = _edited(values, startUpCurrentLevelMode=MODE_PREVIOUS, startUpCurrentLevel="not a number")
    assert validate_settings(COLOR, chosen, _limits(), _lists(), True, seeds=seeds) == {}
    assert [(p.value) for p in _plans(chosen, seeds)] == [255]


def test_leaving_the_mode_on_not_read_changes_nothing_whatever_the_text_says():
    values = _seed(None, 2700)
    seeds = seed_values(COLOR, values)
    chosen = _edited(values, startUpCurrentLevel="30")           # mode still "unread"
    assert validate_settings(COLOR, chosen, _limits(), _lists(), True, seeds=seeds) == {}
    assert _plans(chosen, seeds) == []


def test_a_caller_with_no_mode_field_still_sees_the_text_as_the_value():
    """Callers (and old tests) that carry only the setting's own field keep working: 255 in
    the text of a null_writable setting is the null."""
    plans = planned_writes(DIMMER, {"startUpCurrentLevel": "255"}, {"startUpCurrentLevel": 50},
                           _limits(), _lists(), True)
    assert [p.value for p in plans] == [255]
    assert coerce_value(LEVEL, "30", Bounds(1, 100)) == (30, "")
    assert coerce_value(LEVEL, "255", Bounds(1, 100)) == (255, "")


def test_a_numeric_setting_that_is_not_null_writable_cannot_plan_a_null():
    plain = dataclasses.replace(LEVEL, null_writable=False)
    assert coerce_value(plain, "255", Bounds(1, 100))[0] is None
    assert plain.wire_value(255) == 255 or plain.to_wire is not None     # never turned into None
    assert plain.wire_value(255) is not None


def test_the_mode_menu_rows_lead_with_not_read_only_while_unread():
    offer = next(o for o in offered_settings(COLOR, _limits(), _lists(), True)
                 if o.setting.key == "startUpCurrentLevel")
    read = mode_rows(offer, lambda key: True, current=MODE_VALUE)
    assert read == [(MODE_PREVIOUS, "Previous brightness"), (MODE_VALUE, "A set brightness")]
    unread = mode_rows(offer, lambda key: False, current=MODE_UNREAD)
    assert unread[0] == (device_settings.UNREAD_OPTION_ID, device_settings.UNREAD_OPTION_LABEL)
    # a dialog seeded unread whose setting has since been read keeps the row its value needs
    assert mode_rows(offer, lambda key: True, current=MODE_UNREAD)[0][0] == MODE_UNREAD


def test_startuponoff_always_lists_previous_and_choosing_it_plans_a_null_write():
    lists = _lists({0x0006: _LISTS[0x0006]})
    for state in (0, 1, 2):
        rows = [v for v, _ in device_settings.picker_rows(
            offered_settings("matterRelay", _limits(), lists, True)[0], lambda key: True, state=state)]
        assert rows == ["255", "0", "1", "2"]
        plans = planned_writes("matterRelay", {"startUpOnOff": "255"}, {"startUpOnOff": state},
                               _limits(), lists, True, seeds={"startUpOnOff": str(state)})
        assert [(p.value, p.previous) for p in plans] == [(255, state)]
    # already null: the seed is "255" and choosing it again writes nothing
    assert planned_writes("matterRelay", {"startUpOnOff": "255"}, {"startUpOnOff": 255},
                          _limits(), lists, True, seeds={"startUpOnOff": "255"}) == []


# ---------------------------------------------------------------------------
# Reports -> states, through the real handlers and DeviceSync
# ---------------------------------------------------------------------------

def _colour_node(level=127, temp=370, limits=(153, 500)):
    raw = copy.deepcopy(LIGHTING_COLOR_DIMMER_NODE)
    raw["node_id"] = 0x48
    raw["attributes"].update({
        "1/8/16384": level, "1/8/65531": [0, 16384, 65528, 65529, 65531, 65532, 65533],
        "1/768/7": 370, "1/768/16395": limits[0], "1/768/16396": limits[1], "1/768/16400": temp,
        "1/768/65531": [0, 1, 7, 8, 16395, 16396, 16400, 65528, 65529, 65531, 65532, 65533],
    })
    return raw


def _dimmer_node(level=127):
    raw = copy.deepcopy(LIGHTING_DIMMER_NODE)
    raw["node_id"] = 0x49
    raw["attributes"]["1/8/16384"] = level
    return raw


def _report(ds, nid, cluster, attribute, value):
    ds.handle_event(MatterEvent(kind=protocol.EVT_ATTRIBUTE_UPDATED, node_id=nid, endpoint=1,
                                cluster=cluster, attribute=attribute, value=value))


@pytest.mark.parametrize("make,type_id", [(_dimmer_node, DIMMER), (_colour_node, COLOR)])
def test_the_level_report_becomes_a_percentage_state_on_both_dimmer_types(ds, indigo_env, make, type_id):
    _i, devices = indigo_env
    raw = make()
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    dev = devices[ds.lookup(nid, 1, type_id)]
    assert dev.states["startUpCurrentLevel"] == 50
    assert dev.states["startUpCurrentLevel.ui"] == "50%"
    assert ds.setting_primed(dev.id, "startUpCurrentLevel")
    _report(ds, nid, 0x0008, 0x4000, 254)
    assert dev.states["startUpCurrentLevel"] == 100
    _report(ds, nid, 0x0008, 0x4000, 0)                       # the spec's "minimum level"
    assert dev.states["startUpCurrentLevel"] == 1
    _report(ds, nid, 0x0008, 0x4000, None)                    # null is an answer, not "reported no value"
    assert dev.states["startUpCurrentLevel"] == 255
    assert dev.states["startUpCurrentLevel.ui"] == "previous brightness"


@pytest.mark.parametrize("make,type_id", [(_dimmer_node, DIMMER), (_colour_node, COLOR)])
def test_a_null_level_does_not_log_the_generic_reported_no_value_line(ds, indigo_env, mock_logger, make, type_id):
    raw = make(level=None)
    ds.create_from_raw(raw, "Lamp")
    lines = [str(c) for c in mock_logger.info.call_args_list]
    assert not any("no value (null)" in line for line in lines), lines
    dev = indigo_env[1][ds.lookup(raw["node_id"], 1, type_id)]
    assert dev.states["startUpCurrentLevel"] == 255


def test_the_temperature_report_is_kelvin_and_null_is_previous(ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    dev = devices[ds.lookup(nid, 1, COLOR)]
    assert dev.states["startUpColorTemperature"] == mireds_to_kelvin(370)
    _report(ds, nid, 0x0300, 0x4010, 250)
    assert dev.states["startUpColorTemperature"] == 4000
    assert dev.states["startUpColorTemperature.ui"] == "4000 K"
    _report(ds, nid, 0x0300, 0x4010, None)
    assert dev.states["startUpColorTemperature"] == 65535
    assert dev.states["startUpColorTemperature.ui"] == "previous white temperature"
    assert not any("no value (null)" in str(c) for c in mock_logger.info.call_args_list)


def test_a_colour_clusters_0x4000_is_not_the_levels_startup_attribute(ds, indigo_env):
    """ColorControl 0x4000 is EnhancedCurrentHue. The handler inherits LevelControl's, and
    must not route it (or its null) to the brightness setting."""
    _i, devices = indigo_env
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    dev = devices[ds.lookup(nid, 1, COLOR)]
    before = (dev.states["startUpCurrentLevel"], dev.states["startUpCurrentLevel.ui"])
    _report(ds, nid, 0x0300, 0x4000, 90)
    _report(ds, nid, 0x0300, 0x4000, None)
    assert (dev.states["startUpCurrentLevel"], dev.states["startUpCurrentLevel.ui"]) == before
    assert 0x4000 not in ColorControlHandler.accepts_null_attributes
    assert 0x4000 in LevelControlHandler.accepts_null_attributes
    assert ColorControlHandler.accepts_null_attributes == frozenset({0x4010})


@pytest.mark.parametrize("handler,attribute,value", [
    (LevelControlHandler(), 0x4000, 127), (LevelControlHandler(), 0x4000, None),
    (ColorControlHandler(), 0x4010, 370), (ColorControlHandler(), 0x4010, None),
])
def test_a_fielded_device_without_the_state_gets_no_write(handler, attribute, value):
    bare = SimpleNamespace(states={"onOffState": False})
    assert handler.on_attribute_update(bare, attribute, value) == {}
    assert handler.on_attribute_update(SimpleNamespace(), attribute, value) == {}


@pytest.mark.parametrize("handler,attribute", [(LevelControlHandler(), 0x4000), (ColorControlHandler(), 0x4010)])
def test_a_report_that_is_no_number_writes_nothing(handler, attribute):
    dev = SimpleNamespace(states={"startUpCurrentLevel": 5, "startUpColorTemperature": 5})
    for junk in ("abc", [1], {"0": 1}, float("inf")):
        assert handler.on_attribute_update(dev, attribute, junk) == {}


def test_a_replayed_reading_converts_once_not_twice(ds, indigo_env):
    """The readings cache holds what the DEVICE said (wire units, None for null): a re-prime
    replays it through the handler, which converts again. Caching the display value would
    turn 50% into 100%."""
    _i, devices = indigo_env
    raw = _colour_node(level=127, temp=370)
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    dev = devices[ds.lookup(nid, 1, COLOR)]
    _report(ds, nid, 0x0008, 0x4000, 102)                      # 40%
    assert ds._setting_readings[nid][(1, 0x0008, 0x4000)] == pct_to_wire_level(40)
    assert ds._setting_readings[nid][(1, 0x0300, 0x4010)] == kelvin_to_mireds(mireds_to_kelvin(370))
    # (not mark_setting_unread, which deliberately FORGETS the cached reading)
    ds._settings_primed.discard((dev.id, "startUpCurrentLevel"))
    dev.states["startUpCurrentLevel"] = 77                    # a stale state the replay must correct
    ds.reprime_settings(dev)
    assert dev.states["startUpCurrentLevel"] == 40
    _report(ds, nid, 0x0008, 0x4000, None)
    assert ds._setting_readings[nid][(1, 0x0008, 0x4000)] is None
    ds._settings_primed.discard((dev.id, "startUpCurrentLevel"))
    dev.states["startUpCurrentLevel"] = 77
    ds.reprime_settings(dev)
    assert dev.states["startUpCurrentLevel"] == 255
    assert dev.states["startUpCurrentLevel.ui"] == "previous brightness"


def test_the_two_attributes_stop_being_reported_as_not_offered_but_their_neighbours_stay_listed(ds, indigo_env):
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    from test_device_sync import _parsed, _unoffered
    pairs = _unoffered(ds.survey_node(_parsed(raw)))
    assert (0x0008, 0x4000) not in pairs and (0x0300, 0x4010) not in pairs
    # OnLevel / Options etc. are NOT settings of this change: still named when the lamp has them
    raw2 = copy.deepcopy(raw)
    raw2["attributes"]["1/8/65531"] = [0, 15, 16, 17, 20, 16384, 65528, 65529, 65531, 65532, 65533]
    raw2["attributes"]["1/768/65531"] = [0, 1, 7, 8, 15, 16395, 16396, 16400, 65528, 65529, 65531, 65532, 65533]
    ds2_pairs = _unoffered(ds.survey_node(_parsed(raw2)))
    for pair in ((0x0008, 0x000F), (0x0008, 0x0010), (0x0008, 0x0011), (0x0008, 0x0014), (0x0300, 0x000F)):
        assert pair in ds2_pairs, pair


# ---------------------------------------------------------------------------
# The plugin callbacks: the Mode menu, and a null write end to end
# ---------------------------------------------------------------------------

def _colour_dev(ds, devices):
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    dev = devices[ds.lookup(raw["node_id"], 1, COLOR)]
    dev.pluginProps["createdTypeId"] = COLOR
    return raw, dev


def test_the_mode_menu_comes_through_the_one_get_setting_options_callback(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger)
    rows = _rows(plugin_cls, stub, dev, COLOR, "startUpCurrentLevelMode")
    assert rows == [(MODE_PREVIOUS, "Previous brightness"), (MODE_VALUE, "A set brightness")]
    rows = _rows(plugin_cls, stub, dev, COLOR, "startUpColorTemperatureMode")
    assert [r[0] for r in rows] == [MODE_PREVIOUS, MODE_VALUE]
    assert _rows(plugin_cls, stub, dev, COLOR, "startUpCurrentLevel") == []     # the typed field is no menu
    ds.mark_setting_unread(dev.id, "startUpCurrentLevel")
    assert _rows(plugin_cls, stub, dev, COLOR, "startUpCurrentLevelMode")[0][0] == MODE_UNREAD


def test_opening_and_saving_an_untouched_colour_dialog_submits_no_write(plugin_cls, ds, indigo_env, mock_logger):
    from unittest.mock import MagicMock
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    runtime = MagicMock()
    stub = _stub(plugin_cls, ds, mock_logger, runtime=runtime, matter=MagicMock())
    stub._apply_setting = MagicMock(return_value="coro")
    values = _open(plugin_cls, stub, dev, COLOR)
    assert values["startUpCurrentLevelMode"] == MODE_VALUE and values["startUpCurrentLevel"] == "50"
    assert plugin_cls.validateDeviceConfigUi(stub, dict(values), COLOR, dev.id)[0] is True
    plugin_cls.closedDeviceConfigUi(stub, dict(values), False, COLOR, dev.id)
    runtime.submit.assert_not_called()


def test_choosing_previous_in_the_dialog_submits_one_null_write(plugin_cls, ds, indigo_env, mock_logger):
    from unittest.mock import MagicMock
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    runtime = MagicMock()
    stub = _stub(plugin_cls, ds, mock_logger, runtime=runtime, matter=MagicMock())
    stub._apply_setting = MagicMock(return_value="coro")
    values = _open(plugin_cls, stub, dev, COLOR)
    values["startUpColorTemperatureMode"] = MODE_PREVIOUS
    stub.matter.connected = True
    assert plugin_cls.validateDeviceConfigUi(stub, dict(values), COLOR, dev.id)[0] is True
    plugin_cls.closedDeviceConfigUi(stub, dict(values), False, COLOR, dev.id)
    plan = stub._apply_setting.call_args.args[3]
    assert (plan.setting.key, plan.value) == ("startUpColorTemperature", 65535)
    assert stub._apply_setting.call_count == 1


def test_a_confirmed_null_write_records_previous_with_its_display_text(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    matter = _Matter(read=None)
    stub = _stub(plugin_cls, ds, mock_logger, matter=matter)
    _run_apply(plugin_cls, stub, dev, PlannedWrite(LEVEL, 255, 50), node=0x48)
    assert [w.value for w in matter.writes] == [None]
    assert dev.states["startUpCurrentLevel"] == 255
    assert dev.states["startUpCurrentLevel.ui"] == "previous brightness"
    assert dev.states["settingsError"] == ""


def test_a_null_write_the_device_ignored_records_what_it_still_holds_in_display_units(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=pct_to_wire_level(50)))
    _run_apply(plugin_cls, stub, dev, PlannedWrite(LEVEL, 255, 50), node=0x48)
    assert dev.states["startUpCurrentLevel"] == 50
    assert dev.states["settingsError"] == (
        "Brightness after a power cut: the device ignored the change (still 50%)")


def test_a_landed_kelvin_write_shows_the_typed_value_not_the_rounded_back_one(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=370))
    _run_apply(plugin_cls, stub, dev, PlannedWrite(TEMP, 2700, None), node=0x48)
    assert dev.states["startUpColorTemperature"] == 2700
    assert dev.states["settingsError"] == ""


def test_a_lamp_that_lacks_a_startup_attribute_has_that_state_withdrawn_and_an_unknown_list_keeps_it():
    """getDeviceStateList's per-unit withdrawal (#190) is by setting key, so it covers the new
    states with no new code: a positive NO withdraws, unknown keeps."""
    lists = _lists({0x0006: _LISTS[0x0006], 0x0008: [0, 65528], 0x0300: _LISTS[0x0300]})
    assert [s.key for s in device_settings.unimplemented_states(COLOR, lists)] == ["startUpCurrentLevel"]
    assert device_settings.unimplemented_states(COLOR, _lists({})) == []
