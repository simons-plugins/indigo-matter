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
                                    "huge", "inf", "bool", "below range", "above range",
                                    "one below", "one above", "fraction", "numeric text"])
def test_no_combination_of_intent_and_read_back_raises_or_calls_a_null_write_unreadable(
        setting, intent, answer):
    """The whole matrix {number, null} x {number, None, NO_ANSWER, garbage}."""
    intended = setting.null_state if intent == "null" else {LEVEL: 60, TEMP: 2700, STARTUP: 1}[setting]
    wire_intended = setting.wire_value(intended)
    reads, kwargs = {
        "number": (wire_intended if wire_intended is not None else 100, {}), "other number": (3, {}), "none": (None, {}),
        "no answer": (None, {"read_error": TimeoutError("x")}), "garbage": ("abc", {}),
        "list": ([1], {}), "huge": (10 ** 40, {}), "inf": (float("inf"), {}), "bool": (True, {}),
        "below range": (-7, {}), "above range": (300000, {}),
        "one below": ((wire_intended if wire_intended is not None else 100) - 1, {}),
        "one above": ((wire_intended if wire_intended is not None else 100) + 1, {}),
        "fraction": ((wire_intended if wire_intended is not None else 100) + 0.5, {}),
        "numeric text": (str(wire_intended if wire_intended is not None else 100), {}),
    }[answer]
    _client, ok, message, observed, causes = _apply(setting, intended, reads=reads, **kwargs)
    assert isinstance(ok, bool) and isinstance(message, str) and message
    # the one success for a null intent is a null read-back; for a number, the number sent
    # SUCCESS iff the wire read-back equals the wire value sent (None for a null intent): nothing
    # nearby, clamped, out of range, fractional, textual or boolean ever counts.
    holds_what_was_sent = intent == "number" and wire_intended is not None and answer == "number"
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


def test_a_caller_with_no_mode_field_sees_the_text_as_the_value_but_never_a_null():
    """For a Mode-bearing setting null comes ONLY from Mode == previous: with no Mode field a typed
    255 is out of range, exactly as in "a set value" mode (review item 6)."""
    values = {"startUpCurrentLevel": "255"}
    assert planned_writes(DIMMER, values, {"startUpCurrentLevel": 50}, _limits(), _lists(), True) == []
    errors = validate_settings(DIMMER, values, _limits(), _lists(), True)
    assert "between 1 and 100%" in errors["startUpCurrentLevel"]
    plans = planned_writes(DIMMER, {"startUpCurrentLevel": "30"}, {"startUpCurrentLevel": 50},
                           _limits(), _lists(), True)
    assert [p.value for p in plans] == [30]
    # the same typed 255 on a PICKER (no Mode by design) is still the null choice
    plans = planned_writes("matterRelay", {"startUpOnOff": "255"}, {"startUpOnOff": 1}, _limits(),
                           _lists({0x0006: _LISTS[0x0006]}), True)
    assert [p.value for p in plans] == [255]
    assert coerce_value(LEVEL, "30", Bounds(1, 100)) == (30, "")


def test_a_numeric_setting_that_is_not_null_writable_cannot_plan_a_null():
    plain = dataclasses.replace(LEVEL, null_writable=False)
    assert coerce_value(plain, "255", Bounds(1, 100))[0] is None
    assert plain.wire_value(255) is not None                              # never turned into None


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


# --- review: success iff the WIRE read-back equals the wire value sent ------------------

@pytest.mark.parametrize("setting,intended,read,note", [
    (LEVEL, 100, 300, "out of range"),            # clamped to 100% by from_wire if it were converted
    (LEVEL, 100, 10 ** 40, "out of range"),
    (LEVEL, 100, 255, "out of range"),            # 255 is the null encoding, never a numeric level
    (LEVEL, 1, -7, "out of range"),
    (TEMP, 2700, 0, "out of range"),              # mireds 0 is not a colour temperature
    (TEMP, 2700, 70000, "out of range"),
])
def test_a_read_back_outside_the_attributes_range_is_not_a_value_never_a_clamped_success(
        setting, intended, read, note):
    _client, ok, message, observed, causes = _apply(setting, intended, reads=read)
    assert ok is False
    assert "not a value" in message and note in message and "is now" not in message
    assert observed == [] and causes and "unreadable" in causes[0]


@pytest.mark.parametrize("setting,intended,read,sent", [
    (LEVEL, 1, 0, 3), (LEVEL, 1, 1, 3), (LEVEL, 1, 2, 3),     # all show as 1%
    (LEVEL, 50, 128, 127), (LEVEL, 50, 126, 127),             # 50% either way
    (LEVEL, 100, 253, 254),
    (TEMP, 2700, 371, 370), (TEMP, 2700, 369, 370),
])
def test_a_nearby_read_back_is_a_failure_even_when_the_display_coincides_and_says_so(
        setting, intended, read, sent):
    _client, ok, message, observed, causes = _apply(setting, intended, reads=read)
    assert ok is False and "NOT applied" in message and "is now" not in message
    shown = setting.display_value(read)
    if shown == intended:      # "still reports 50% after being asked for 50%" would contradict itself
        assert "slightly different value" in message
        assert f"{read} on the device, {sent} sent" in message
        assert "slightly different value" in causes[0]
    assert observed == [shown]


def test_the_landed_verdict_is_carried_not_inferred_from_display_equality():
    ok, message = verify_write(LEVEL, 50, 50, landed=False, wire_note="128 on the device, 127 sent")
    assert ok is False and "slightly different value: 128 on the device, 127 sent" in message
    assert verify_write(LEVEL, 50, 50, landed=True)[0] is True
    assert verify_write(LEVEL, 50, 50)[0] is True                       # legacy callers


def test_a_bool_read_back_is_never_a_value():
    assert verify_write(STARTUP, 1, True)[0] is False


# --- review item 1: errors must land on a VISIBLE field ---------------------------------

def _validate(plugin_cls, stub, values, dev):
    result = plugin_cls.validateDeviceConfigUi(stub, dict(values), COLOR, dev.id)
    return result[0], (dict(result[2]) if len(result) > 2 else {})


@pytest.mark.parametrize("why", ["disconnected", "unreachable"])
def test_an_unwritable_previous_choice_errors_on_the_mode_menu(plugin_cls, ds, indigo_env, mock_logger, why):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=SimpleNamespace(connected=(why != "disconnected")))
    values = _open(plugin_cls, stub, dev, COLOR)
    if why == "unreachable":
        dev.errorState = "unreachable"
    chosen = {**values, "startUpCurrentLevelMode": MODE_PREVIOUS}
    ok, errors = _validate(plugin_cls, stub, chosen, dev)
    assert ok is False
    assert list(errors) == ["startUpCurrentLevelMode"], "the typed field is hidden in this mode"
    assert "Clear the field" not in errors["startUpCurrentLevelMode"]
    assert "menu back" in errors["startUpCurrentLevelMode"]


@pytest.mark.parametrize("why", ["disconnected", "unreachable"])
def test_an_unwritable_set_value_still_errors_on_the_typed_field(plugin_cls, ds, indigo_env, mock_logger, why):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=SimpleNamespace(connected=(why != "disconnected")))
    values = _open(plugin_cls, stub, dev, COLOR)
    if why == "unreachable":
        dev.errorState = "unreachable"
    chosen = {**values, "startUpCurrentLevel": "30"}                    # mode stays "a set value"
    ok, errors = _validate(plugin_cls, stub, chosen, dev)
    assert ok is False and list(errors) == ["startUpCurrentLevel"]
    assert "Clear the field" in errors["startUpCurrentLevel"]


def test_the_error_field_is_the_menu_for_previous_and_the_typed_field_otherwise():
    for mode, expected in ((MODE_PREVIOUS, "startUpCurrentLevelMode"), (MODE_VALUE, "startUpCurrentLevel"),
                           (MODE_UNREAD, "startUpCurrentLevelMode")):
        assert device_settings.error_field(LEVEL, {"startUpCurrentLevelMode": mode}) == expected
    assert device_settings.error_field(STARTUP, {}) == "startUpOnOff"
    assert device_settings.error_field(LEVEL, {}) == "startUpCurrentLevel"      # no Mode submitted


# --- review item 5: a primed picker with an unknown state is never seeded blank -----------

def test_a_primed_picker_whose_state_is_unreadable_is_seeded_with_the_unread_id_not_blank():
    for state in (None, ""):
        values = config_ui_values("matterRelay", {"startUpOnOff": state}, _limits(),
                                  attribute_list=_lists({0x0006: _LISTS[0x0006]}),
                                  primed=lambda key: True)
        assert values["startUpOnOff"] == device_settings.UNREAD_OPTION_ID
        rows = device_settings.picker_rows(
            offered_settings("matterRelay", _limits(), _lists({0x0006: _LISTS[0x0006]}), True)[0],
            lambda key: True, current=values["startUpOnOff"], state=state)
        assert rows[0][0] == device_settings.UNREAD_OPTION_ID        # the seeded value matches a row
        assert planned_writes("matterRelay", values, {"startUpOnOff": state}, _limits(),
                              _lists({0x0006: _LISTS[0x0006]}), True, primed=lambda key: True,
                              seeds=seed_values("matterRelay", values)) == []


# --- review item 7: the end-to-end guarantee for a setting that is NOT null_writable -------

@pytest.mark.parametrize("state", [0, 1, 2, 255])
def test_a_setting_that_is_not_null_writable_can_never_plan_a_null_end_to_end(monkeypatch, state):
    import matter_handlers.settings as registry
    plain = dataclasses.replace(STARTUP, null_writable=False)
    monkeypatch.setattr(registry, "SETTINGS", tuple(plain if s.key == "startUpOnOff" else s
                                                    for s in registry.SETTINGS))
    assert settings_for_type("matterRelay")[0].null_writable is False
    lists = _lists({0x0006: _LISTS[0x0006]})
    values = {"startUpOnOff": "255"}                       # the null row, submitted
    assert planned_writes("matterRelay", values, {"startUpOnOff": state}, _limits(), lists, True) == []
    assert validate_settings("matterRelay", values, _limits(), lists, True,
                             states={"startUpOnOff": state}) == {}
    assert planned_writes("matterRelay", values, {"startUpOnOff": state}, _limits(), lists, True,
                          seeds={"startUpOnOff": "unread"}) == []


# --- review item 4: the plugin-level seed paths with Mode values --------------------------

_CONNECTED = SimpleNamespace(connected=True)


def _fatal(*_a, **_k):
    raise AssertionError("a write was submitted")


@pytest.mark.parametrize("connected", [True, False])
def test_untouched_save_of_a_null_holding_lamp_writes_nothing(plugin_cls, ds, indigo_env, mock_logger, connected):
    """Must fail if _remember_seed is handed raw values instead of seed_values(...): the raw seed
    for "previous" is the blank typed text, which differs from the logical "255" submitted."""
    _i, devices = indigo_env
    raw = _colour_node(level=None, temp=None)
    ds.create_from_raw(raw, "Lamp")
    dev = devices[ds.lookup(raw["node_id"], 1, COLOR)]
    dev.pluginProps["createdTypeId"] = COLOR
    stub = _stub(plugin_cls, ds, mock_logger, matter=SimpleNamespace(connected=connected),
                 runtime=SimpleNamespace(submit=_fatal))
    stub._apply_setting = _fatal
    values = _open(plugin_cls, stub, dev, COLOR)
    assert values["startUpCurrentLevelMode"] == MODE_PREVIOUS
    assert values["startUpColorTemperatureMode"] == MODE_PREVIOUS
    result = plugin_cls.validateDeviceConfigUi(stub, dict(values), COLOR, dev.id)
    assert result[0] is True and (len(result) < 3 or not dict(result[2]))
    plugin_cls.closedDeviceConfigUi(stub, dict(values), False, COLOR, dev.id)


def test_mode_menu_keeps_the_unread_row_for_a_dialog_seeded_unread(plugin_cls, ds, indigo_env, mock_logger):
    """On a PRIMED device: must fail if getSettingOptions passes current=None."""
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    assert ds.setting_primed(dev.id, "startUpCurrentLevel")
    stub = _stub(plugin_cls, ds, mock_logger)
    rows = plugin_cls.getSettingOptions(
        stub, filter="startUpCurrentLevelMode",
        valuesDict={**dev.pluginProps, "startUpCurrentLevelMode": MODE_UNREAD},
        typeId=COLOR, targetId=dev.id)
    assert rows[0][0] == MODE_UNREAD


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def _two_windows(plugin_cls, ds, indigo_env, mock_logger):
    """A opens while the lamp holds null (Mode previous) and stays open; the lamp is set to 40%
    elsewhere; >600 s later B opens (seed 40) and replaces A's abandoned-looking slot."""
    from unittest.mock import MagicMock
    _i, devices = indigo_env
    raw = _colour_node(level=None, temp=2700 and 370)
    ds.create_from_raw(raw, "Lamp")
    dev = devices[ds.lookup(raw["node_id"], 1, COLOR)]
    dev.pluginProps["createdTypeId"] = COLOR
    clock = _Clock()
    stub = _stub(plugin_cls, ds, mock_logger, matter=_CONNECTED, runtime=MagicMock(), _seed_clock=clock)
    stub._apply_setting = MagicMock(return_value="coro")
    a = _open(plugin_cls, stub, dev, COLOR)
    assert a["startUpCurrentLevelMode"] == MODE_PREVIOUS
    _report(ds, raw["node_id"], 0x0008, 0x4000, pct_to_wire_level(40))
    clock.now += 601
    b = _open(plugin_cls, stub, dev, COLOR)
    assert (b["startUpCurrentLevelMode"], b["startUpCurrentLevel"]) == (MODE_VALUE, "40")
    return dev, stub, a, b


def test_an_older_windows_untouched_previous_is_not_written(plugin_cls, ds, indigo_env, mock_logger):
    dev, stub, a, _b = _two_windows(plugin_cls, ds, indigo_env, mock_logger)
    plugin_cls.closedDeviceConfigUi(stub, dict(a), False, COLOR, dev.id)
    stub._apply_setting.assert_not_called()                   # A's untouched "previous" is NOT written
    assert any("older settings window" in str(c) for c in mock_logger.warning.call_args_list)


def test_validation_refuses_the_older_windows_previous_on_the_mode_menu(plugin_cls, ds, indigo_env, mock_logger):
    dev, stub, a, _b = _two_windows(plugin_cls, ds, indigo_env, mock_logger)
    ok, _values, errors = plugin_cls.validateDeviceConfigUi(stub, dict(a), COLOR, dev.id)
    assert ok is False and list(errors) == ["startUpCurrentLevelMode"]
    assert "older settings window" in errors["startUpCurrentLevelMode"]


def test_the_newer_window_choosing_previous_deliberately_is_still_written(plugin_cls, ds, indigo_env, mock_logger):
    dev, stub, _a, b = _two_windows(plugin_cls, ds, indigo_env, mock_logger)
    b["startUpCurrentLevelMode"] = MODE_VALUE
    b["startUpCurrentLevel"] = "55"
    plugin_cls.closedDeviceConfigUi(stub, dict(b), False, COLOR, dev.id)
    assert [c.args[3].value for c in stub._apply_setting.call_args_list] == [55]


def test_an_ambiguous_slot_refuses_a_previous_choice_on_the_mode_menu(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=_CONNECTED)
    first = _open(plugin_cls, stub, dev, COLOR)
    _open(plugin_cls, stub, dev, COLOR)                      # a second dialog: the slot is ambiguous
    first["startUpCurrentLevelMode"] = MODE_PREVIOUS
    ok, _values, errors = plugin_cls.validateDeviceConfigUi(stub, dict(first), COLOR, dev.id)
    assert ok is False and list(errors) == ["startUpCurrentLevelMode"]
    assert "another window" in errors["startUpCurrentLevelMode"]


def test_a_stale_dialog_or_a_device_with_no_node_seeds_every_mode_unread(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger)
    props = {k: v for k, v in dev.pluginProps.items() if k not in ("nodeId", "endpointId")}
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, props, COLOR, dev.id)
    assert values["hasStartUpCurrentLevel"] == "no" and values["hasStartUpColorTemperature"] == "no"
    for key in ("startUpCurrentLevel", "startUpColorTemperature"):
        assert values[f"{key}Mode"] == MODE_UNREAD and values[key] == ""
    # and a brand-new device (id 0)
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {}, COLOR, 0)
    assert values["startUpCurrentLevelMode"] == MODE_UNREAD


def test_the_dialogs_catch_all_fallback_also_hides_the_typed_field(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger)
    stub._setting_limits_lookup = _fatal                        # the settings section blows up
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, dict(dev.pluginProps), COLOR, dev.id)
    assert values["startUpCurrentLevelMode"] == MODE_UNREAD and values["hasStartUpCurrentLevel"] == "no"


# --- review item 4: display text and the confirm path, each on its own -------------------

def test_setting_display_of_the_null_encoding_is_the_words_for_a_numeric_setting(ds, indigo_env):
    _i, devices = indigo_env
    raw = _colour_node()
    ds.create_from_raw(raw, "Lamp")
    dev = devices[ds.lookup(raw["node_id"], 1, COLOR)]
    assert ds._setting_display(dev, LEVEL, 255) == "previous brightness"
    assert ds._setting_display(dev, TEMP, 65535) == "previous white temperature"
    assert ds._setting_display(dev, LEVEL, 40) == "40%"
    assert ds._setting_display(dev, TEMP, 2700) == "2700 K"


def test_the_confirm_path_writes_an_entry_that_carries_the_null_ui_value(plugin_cls, ds, indigo_env, mock_logger):
    """Calls apply_states with the entry _apply_setting builds, not via the display fallback:
    the entry itself must carry the uiValue."""
    from unittest.mock import MagicMock
    _i, devices = indigo_env
    _raw, dev = _colour_dev(ds, devices)
    spy = MagicMock(wraps=ds.apply_states)
    ds.apply_states = spy
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=None))
    _run_apply(plugin_cls, stub, dev, PlannedWrite(LEVEL, 255, 50), node=0x48)
    entries = [e for c in spy.call_args_list for e in c.args[1] if e["key"] == "startUpCurrentLevel"]
    assert entries and entries[0] == {"key": "startUpCurrentLevel", "value": 255,
                                      "uiValue": "previous brightness"}


# --- review item 4: the kelvin replay, beside the level one ------------------------------

def test_a_replayed_temperature_reading_converts_once_not_twice(ds, indigo_env):
    _i, devices = indigo_env
    raw = _colour_node(temp=370)
    ds.create_from_raw(raw, "Lamp")
    nid = raw["node_id"]
    dev = devices[ds.lookup(nid, 1, COLOR)]
    _report(ds, nid, 0x0300, 0x4010, 250)                       # 4000 K
    assert ds._setting_readings[nid][(1, 0x0300, 0x4010)] == 250
    ds._settings_primed.discard((dev.id, "startUpColorTemperature"))
    dev.states["startUpColorTemperature"] = 123
    ds.reprime_settings(dev)
    assert dev.states["startUpColorTemperature"] == 4000      # not mireds_to_kelvin(4000) == 250
    _report(ds, nid, 0x0300, 0x4010, None)
    assert ds._setting_readings[nid][(1, 0x0300, 0x4010)] is None
    ds._settings_primed.discard((dev.id, "startUpColorTemperature"))
    dev.states["startUpColorTemperature"] = 123
    ds.reprime_settings(dev)
    assert dev.states["startUpColorTemperature"] == 65535
    assert dev.states["startUpColorTemperature.ui"] == "previous white temperature"


# --- review item 8: a wire reading the attribute cannot hold writes no state -----------------

@pytest.mark.parametrize("handler,attribute,junk", [
    (ColorControlHandler(), 0x4010, [0, 65535, 70000, -3]),
    (LevelControlHandler(), 0x4000, [255, 256, 1000, -1]),
])
def test_a_report_outside_the_attributes_wire_range_writes_no_state(handler, attribute, junk):
    dev = SimpleNamespace(states={"startUpCurrentLevel": 5, "startUpColorTemperature": 5})
    for wire in junk:
        assert handler.on_attribute_update(dev, attribute, wire) == {}, wire
    assert handler.on_attribute_update(dev, attribute, 0 if attribute == 0x4000 else 1) != {}


# ---------------------------------------------------------------------------
# A report the state cannot hold: the setting stops counting as read (#441, ADR-0024)
# ---------------------------------------------------------------------------

TEMP_KEY, LEVEL_KEY = "startUpColorTemperature", "startUpCurrentLevel"
TEMP_ATTR, LEVEL_ATTR = (0x0300, 0x4010), (0x0008, 0x4000)


def _colour(ds, indigo_env, **node):
    _i, devices = indigo_env
    raw = _colour_node(**node)
    ds.create_from_raw(raw, "Lamp")
    dev = devices[ds.lookup(raw["node_id"], 1, COLOR)]
    dev.pluginProps["createdTypeId"] = COLOR
    return raw["node_id"], dev


def _info(mock_logger):
    return [c.args[0] % c.args[1:] for c in mock_logger.info.call_args_list
            if "not a value this setting can hold" in c.args[0]]


def _held(ds, dev, key):
    """Everything the dialog and the planner would believe about *key* right now."""
    return {"value": dev.states[key], "ui": dev.states.get(f"{key}.ui"), "primed": ds.setting_primed(dev.id, key)}


def _assert_unread(ds, dev, nid, key, attr, was):
    assert dev.states[key] == was                              # the stored value is kept
    assert dev.states[f"{key}.ui"] == "unknown"
    assert not ds.setting_primed(dev.id, key)
    assert (1, *attr) not in ds._setting_readings[nid]


def _next_dialog_plans_null(plugin_cls, ds, mock_logger, dev, mode_key, key):
    """Open the dialog now, choose "previous", and return (seeded mode, planned writes)."""
    stub = _stub(plugin_cls, ds, mock_logger)
    values = _open(plugin_cls, stub, dev, COLOR)
    seeded = values[mode_key]
    seeds = seed_values(COLOR, values)
    plans = planned_writes(COLOR, {**values, mode_key: MODE_PREVIOUS}, dict(dev.states), _limits(), _lists(), True,
                           primed=lambda k: ds.setting_primed(dev.id, k), seeds=seeds)
    return seeded, [(p.setting.key, p.value) for p in plans if p.setting.key == key]


@pytest.mark.parametrize("junk", [0, 65280, 70000, -1])
def test_an_implausible_temperature_after_a_good_reading_keeps_the_value_shows_unknown_and_unreads_it(
        plugin_cls, ds, indigo_env, mock_logger, junk):
    nid, dev = _colour(ds, indigo_env)
    good = dev.states[TEMP_KEY]
    assert ds.setting_primed(dev.id, TEMP_KEY)
    _report(ds, nid, *TEMP_ATTR, junk)
    _assert_unread(ds, dev, nid, TEMP_KEY, TEMP_ATTR, good)
    seeded, plans = _next_dialog_plans_null(plugin_cls, ds, mock_logger, dev, "startUpColorTemperatureMode", TEMP_KEY)
    assert seeded == MODE_UNREAD
    assert plans == [(TEMP_KEY, 65535)]                        # "previous" is a real write, not "no change"


@pytest.mark.parametrize("junk", ["abc", [1], {"0": 1}, float("inf")])
def test_a_non_numeric_report_is_handled_the_same_way(plugin_cls, ds, indigo_env, mock_logger, junk):
    nid, dev = _colour(ds, indigo_env)
    good = dev.states[TEMP_KEY]
    _report(ds, nid, *TEMP_ATTR, junk)
    _assert_unread(ds, dev, nid, TEMP_KEY, TEMP_ATTR, good)
    assert len(_info(mock_logger)) == 1
    seeded, plans = _next_dialog_plans_null(plugin_cls, ds, mock_logger, dev, "startUpColorTemperatureMode", TEMP_KEY)
    assert (seeded, plans) == (MODE_UNREAD, [(TEMP_KEY, 65535)])


@pytest.mark.parametrize("junk", [255, 300, -5])
def test_an_implausible_start_level_is_handled_the_same_way(plugin_cls, ds, indigo_env, mock_logger, junk):
    nid, dev = _colour(ds, indigo_env)
    good = dev.states[LEVEL_KEY]
    _report(ds, nid, *LEVEL_ATTR, junk)
    _assert_unread(ds, dev, nid, LEVEL_KEY, LEVEL_ATTR, good)
    assert ds.setting_primed(dev.id, TEMP_KEY)                 # the sibling setting is untouched
    seeded, plans = _next_dialog_plans_null(plugin_cls, ds, mock_logger, dev, "startUpCurrentLevelMode", LEVEL_KEY)
    assert (seeded, plans) == (MODE_UNREAD, [(LEVEL_KEY, 255)])


@pytest.mark.parametrize("recovery,expected,ui", [(250, 4000, "4000 K"), (None, 65535, "previous white temperature")])
def test_a_later_plausible_or_null_report_restores_value_display_and_primed_status(
        ds, indigo_env, recovery, expected, ui):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    assert not ds.setting_primed(dev.id, TEMP_KEY)
    _report(ds, nid, *TEMP_ATTR, recovery)
    assert (dev.states[TEMP_KEY], dev.states[f"{TEMP_KEY}.ui"]) == (expected, ui)
    assert ds.setting_primed(dev.id, TEMP_KEY)
    assert (1, *TEMP_ATTR) in ds._setting_readings[nid]


def test_a_snapshot_with_an_implausible_value_flags_it_after_the_batch_never_mid_loop(ds, indigo_env, monkeypatch):
    calls = []
    real = ds.apply_states

    def spy(dev_id, kvlist, **kw):
        calls.append([(kv["key"], kv.get("uiValue")) for kv in kvlist])
        return real(dev_id, kvlist, **kw)

    monkeypatch.setattr(ds, "apply_states", spy)
    nid, dev = _colour(ds, indigo_env, level=127, temp=0)
    flags = [i for i, c in enumerate(calls) if (TEMP_KEY, "unknown") in c]
    batches = [i for i, c in enumerate(calls) if any(k == LEVEL_KEY for k, _ in c) and (TEMP_KEY, "unknown") not in c]
    assert flags and batches and min(flags) > max(batches), calls
    assert dev.states[LEVEL_KEY] == 50 and ds.setting_primed(dev.id, LEVEL_KEY)       # the batch still landed
    assert dev.states[f"{TEMP_KEY}.ui"] == "unknown"
    assert not ds.setting_primed(dev.id, TEMP_KEY)
    assert (1, *TEMP_ATTR) not in ds._setting_readings[nid]
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) == (0,)       # the restart path keeps what it said


def test_a_write_that_got_no_answer_forgets_what_the_device_reported_before(ds, indigo_env):
    """After such a write the lamp may hold the new value: "Device reports 0" would be a guess."""
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) == (0,)
    ds.mark_setting_unread(dev.id, TEMP_KEY)                          # what plugin.py does on no answer
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) is None
    assert not ds.setting_primed(dev.id, TEMP_KEY)


def test_the_info_is_logged_once_per_device_and_attribute_and_repeats_go_to_debug(ds, indigo_env, mock_logger):
    nid, dev = _colour(ds, indigo_env)
    for _ in range(3):
        _report(ds, nid, *TEMP_ATTR, 0)
    info = _info(mock_logger)
    assert len(info) == 1
    assert all(word in info[0] for word in ("Lamp", "White temperature after a power cut", "reported 0"))
    assert sum("not a value this setting can hold" in str(c) for c in mock_logger.debug.call_args_list) == 2
    _report(ds, nid, *LEVEL_ATTR, 255)                          # a different attribute is its own first
    assert len(_info(mock_logger)) == 2
    assert "Brightness after a power cut" in _info(mock_logger)[1]


def test_a_failure_to_mark_unknown_never_stops_a_sibling_states_write(ds, indigo_env, monkeypatch):
    """Make it fatal: the temperature flag write raises. Neither the live report nor the snapshot
    prime may lose the level (flagged, or with a real value) for it."""
    real = ds.apply_states

    def boom(dev_id, kvlist, **kw):
        if any(kv["key"] == TEMP_KEY and kv.get("uiValue") == "unknown" for kv in kvlist):
            raise RuntimeError("indigo refused")
        return real(dev_id, kvlist, **kw)

    monkeypatch.setattr(ds, "apply_states", boom)
    nid, dev = _colour(ds, indigo_env, level=102, temp=0)      # snapshot: real level, bad temperature
    assert dev.states[LEVEL_KEY] == 40 and ds.setting_primed(dev.id, LEVEL_KEY)
    assert not ds.setting_primed(dev.id, TEMP_KEY)             # still un-read although the flag failed
    _report(ds, nid, *LEVEL_ATTR, 255)                         # live: the sibling is flagged in spite of it
    _report(ds, nid, *TEMP_ATTR, 0)
    assert dev.states[f"{LEVEL_KEY}.ui"] == "unknown"
    _report(ds, nid, *LEVEL_ATTR, 254)
    assert dev.states[LEVEL_KEY] == 100


def test_a_device_without_the_state_key_gets_no_write_and_no_log(ds, indigo_env, mock_logger, monkeypatch):
    nid, dev = _colour(ds, indigo_env)
    for key in (TEMP_KEY, f"{TEMP_KEY}.ui", LEVEL_KEY, f"{LEVEL_KEY}.ui"):
        dev.states.pop(key, None)
    monkeypatch.setattr(ds, "apply_states", _fatal)
    primed_before = set(ds._settings_primed)
    for attr, junk in ((TEMP_ATTR, 0), (LEVEL_ATTR, 255), (TEMP_ATTR, "abc")):
        _report(ds, nid, *attr, junk)
    assert _info(mock_logger) == []
    assert not any("not a value this setting can hold" in str(c) for c in mock_logger.debug.call_args_list)
    assert ds._settings_primed == primed_before


# ---------------------------------------------------------------------------
# The unread row says what the device reported, when it DID answer (#441, ADR-0024)
# ---------------------------------------------------------------------------

TEMP_MODE = "startUpColorTemperatureMode"
READ_LABEL = device_settings.UNREAD_OPTION_LABEL


def _mode_rows(plugin_cls, ds, mock_logger, dev, key=TEMP_MODE):
    return _rows(plugin_cls, _stub(plugin_cls, ds, mock_logger), dev, COLOR, key)


def test_a_zero_report_leads_the_mode_menu_with_what_the_device_said(plugin_cls, ds, indigo_env, mock_logger):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    rows = _mode_rows(plugin_cls, ds, mock_logger, dev)
    assert rows[0] == (MODE_UNREAD, "Device reports 0, which is not a valid value (leave unchanged)")
    assert [r[0] for r in rows[1:]] == [MODE_PREVIOUS, MODE_VALUE]
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) == (0,)


def test_a_never_read_setting_keeps_the_ordinary_label(plugin_cls, ds, indigo_env, mock_logger):
    _nid, dev = _colour(ds, indigo_env)
    ds.mark_setting_unread(dev.id, TEMP_KEY)
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) is None
    assert _mode_rows(plugin_cls, ds, mock_logger, dev)[0] == (MODE_UNREAD, READ_LABEL)


@pytest.mark.parametrize("later", [250, None])
def test_a_later_plausible_or_null_report_drops_the_record_and_the_special_label(
        plugin_cls, ds, indigo_env, mock_logger, later):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    _report(ds, nid, *TEMP_ATTR, later)
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) is None
    assert [r[0] for r in _mode_rows(plugin_cls, ds, mock_logger, dev)] == [MODE_PREVIOUS, MODE_VALUE]
    ds.mark_setting_unread(dev.id, TEMP_KEY)                   # unread again for another reason
    assert _mode_rows(plugin_cls, ds, mock_logger, dev)[0] == (MODE_UNREAD, READ_LABEL)


def test_forgetting_a_devices_readings_forgets_what_it_reported(ds, indigo_env):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) == (0,)
    ds._forget_settings_read(dev)
    assert ds.setting_unrepresentable(dev.id, TEMP_KEY) is None


def test_the_label_shows_a_raw_value_briefly_and_a_falsy_one_faithfully(plugin_cls, ds, indigo_env, mock_logger):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, "x" * 80)
    label = _mode_rows(plugin_cls, ds, mock_logger, dev)[0][1]
    assert label.startswith("Device reports '") and len(label) < 90 and "x" * 21 not in label
    assert device_settings.unrepresentable_label("100%s") == (
        "Device reports '100%s', which is not a valid value (leave unchanged)")
    # a recorded None / "" is a record (the sentinel is not None), so it cannot be mistaken for "nothing"
    ds._unrepresentable_raw[(dev.id, TEMP_KEY)] = None
    assert _mode_rows(plugin_cls, ds, mock_logger, dev)[0][1] == (
        "Device reports None, which is not a valid value (leave unchanged)")
    del ds._unrepresentable_raw[(dev.id, TEMP_KEY)]
    assert _mode_rows(plugin_cls, ds, mock_logger, dev)[0] == (MODE_UNREAD, READ_LABEL)


def test_an_accessor_that_raises_leaves_the_ordinary_label_and_the_dialog_working(
        plugin_cls, ds, indigo_env, mock_logger, monkeypatch):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)

    def boom(*_a):
        raise RuntimeError("lookup failed")
    monkeypatch.setattr(ds, "setting_unrepresentable", boom)
    assert _mode_rows(plugin_cls, ds, mock_logger, dev)[0] == (MODE_UNREAD, READ_LABEL)


def test_the_special_label_also_leads_a_plain_picker(plugin_cls, ds, indigo_env, mock_logger):
    _nid, dev = _colour(ds, indigo_env)
    offer = next(o for o in device_settings.offered_settings(COLOR, _limits(), _lists(), True)
                 if o.setting.option_rows(o.bounds, None) is not None)
    ds._unrepresentable_raw[(dev.id, offer.setting.key)] = 7
    rows = device_settings.picker_rows(
        offer, lambda _k: False, unread_label=lambda k: device_settings.unrepresentable_label(7))
    assert rows[0] == (device_settings.UNREAD_OPTION_ID,
                       "Device reports 7, which is not a valid value (leave unchanged)")
    assert device_settings.picker_rows(offer, lambda _k: False)[0] == (device_settings.UNREAD_OPTION_ID, READ_LABEL)


def test_choosing_the_special_row_and_saving_plans_no_write(plugin_cls, ds, indigo_env, mock_logger):
    nid, dev = _colour(ds, indigo_env)
    _report(ds, nid, *TEMP_ATTR, 0)
    values = _open(plugin_cls, _stub(plugin_cls, ds, mock_logger), dev, COLOR)
    assert values[TEMP_MODE] == MODE_UNREAD
    plans = planned_writes(COLOR, values, dict(dev.states), _limits(), _lists(), True,
                           primed=lambda k: ds.setting_primed(dev.id, k), seeds=seed_values(COLOR, values))
    assert [p for p in plans if p.setting.key == TEMP_KEY] == []
