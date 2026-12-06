"""#445: a lamp gets no colour capability it has not claimed (ADR-0025).

Evidence is the ColorControl AttributeList (ADR-0003). Unknown claims nothing for a new
device and changes nothing on an existing one. Nothing here ran on hardware: the fixtures
are the AttributeLists read off two real IKEA KAJPLATS bulbs and a generic colour lamp.
"""
from __future__ import annotations

import importlib
import logging
from types import SimpleNamespace

import pytest

from indigo_fakes import FakeDeviceFactory, FakeDevices, FakeFolderFactory
from matter_handlers.base import NothingSentLogged
from matter_handlers.color_control import ColorControlHandler

pytestmark = pytest.mark.usefixtures("strict_device_states")

KAJPLATS_ATTRS = [2, 7, 8, 15, 16, 16385, 16394, 16395, 16396, 16397, 16400, 65528, 65529, 65531, 65532, 65533]
FULL_COLOUR_ATTRS = [0, 1, 3, 4, 7, 8, 15, 16394, 65528, 65529, 65531, 65532, 65533]
COLOUR_ONLY_ATTRS = [0, 1, 3, 4, 8, 15, 16394, 65528, 65529, 65531, 65532, 65533]
ALL_TRUE = {"SupportsColor": True, "SupportsRGB": True, "SupportsWhite": True, "SupportsWhiteTemperature": True,
            "WhiteTemperatureMin": 2000, "WhiteTemperatureMax": 6500}
CLAIMS = ("SupportsColor", "SupportsRGB", "SupportsWhite", "SupportsWhiteTemperature")


def lamp(attribute_list, node_id=0x30, device_type=268):
    attributes = {"1/29/0": [{"0": device_type, "1": 1}], "1/6/0": False, "1/8/0": 254, "1/768/8": 2}
    if attribute_list is not None:
        attributes["1/768/65531"] = list(attribute_list)
    return {"node_id": node_id, "available": True, "attributes": attributes}


def claims(dev):
    return {key: bool(dev.pluginProps.get(key)) for key in CLAIMS}


@pytest.fixture
def indigo_env(mock_indigo_base):
    indigo = mock_indigo_base
    devices = FakeDevices()
    indigo.devices = devices
    indigo.devices.folder = FakeFolderFactory(devices)
    indigo.device = FakeDeviceFactory(devices)
    indigo.kProtocol = SimpleNamespace(Plugin="plugin")
    return indigo, devices


@pytest.fixture
def ds(indigo_env, mock_logger):
    import device_sync
    importlib.reload(device_sync)
    from matter_handlers.registry import HandlerRegistry
    return device_sync.DeviceSync(HandlerRegistry(), mock_logger)


def created(ds, devices, raw, name="Lamp"):
    ds.create_from_raw(raw, name)
    return devices[ds.lookup(raw["node_id"], 1)]


def forbid_replace(dev):
    """Make a props write fatal. The reconcile swallows exceptions, so also record the call."""
    calls = []

    def boom(props):
        calls.append(props)
        raise AssertionError("replacePluginPropsOnServer must not be called")

    dev.replacePluginPropsOnServer = boom
    return calls


# ---------------------------------------------------------------- creation
def test_kajplats_is_created_with_white_temperature_and_without_rgb(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(KAJPLATS_ATTRS))
    assert claims(dev) == {"SupportsColor": True, "SupportsRGB": False,
                           "SupportsWhite": True, "SupportsWhiteTemperature": True}
    assert dev.pluginProps["WhiteTemperatureMin"] == 2000
    assert dev.pluginProps["WhiteTemperatureMax"] == 6500


def test_full_colour_lamp_keeps_rgb_and_white_temperature(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(FULL_COLOUR_ATTRS, device_type=269))
    assert all(claims(dev).values())


def test_colour_only_lamp_without_ct_gets_no_white_temperature(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(COLOUR_ONLY_ATTRS, device_type=269))
    assert claims(dev) == {"SupportsColor": True, "SupportsRGB": True,
                           "SupportsWhite": False, "SupportsWhiteTemperature": False}


def test_hue_only_or_xy_only_lamps_count_as_colour(ds, indigo_env):
    _indigo, devices = indigo_env
    xy = created(ds, devices, lamp([3, 4, 7, 8, 65531], node_id=0x31))
    hs = created(ds, devices, lamp([0, 1, 8, 65531], node_id=0x32))
    assert claims(xy)["SupportsRGB"] is True
    assert claims(hs)["SupportsRGB"] is True


def test_no_attribute_list_at_creation_is_a_plain_dimmer(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(None))
    assert not any(claims(dev).values())
    assert "WhiteTemperatureMin" not in dev.pluginProps


def test_endpoint_without_colour_control_has_no_colour_props(ds, indigo_env):
    _indigo, devices = indigo_env
    raw = {"node_id": 0x40, "available": True,
           "attributes": {"1/29/0": [{"0": 257, "1": 1}], "1/6/0": False, "1/8/0": 254}}
    dev = created(ds, devices, raw)
    assert dev.deviceTypeId == "matterDimmer"
    assert not any(key in dev.pluginProps for key in CLAIMS)
    relay = created(ds, devices, {"node_id": 0x41, "available": True,
                                  "attributes": {"1/29/0": [{"0": 266, "1": 1}], "1/6/0": False}})
    assert relay.deviceTypeId == "matterRelay"
    assert not any(key in relay.pluginProps for key in CLAIMS)


# ---------------------------------------------------------------- self-heal
def test_evidence_arriving_after_creation_upgrades_once(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(None))
    assert not any(claims(dev).values())
    ds.reconcile_all([lamp(KAJPLATS_ATTRS)])
    assert claims(dev) == {"SupportsColor": True, "SupportsRGB": False,
                           "SupportsWhite": True, "SupportsWhiteTemperature": True}
    assert dev.pluginProps["WhiteTemperatureMin"] == 2000
    calls = forbid_replace(dev)
    ds.reconcile_all([lamp(KAJPLATS_ATTRS)])
    assert calls == []


def test_colour_evidence_arriving_late_upgrades_to_rgb(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(None, device_type=269))
    ds.reconcile_all([lamp(FULL_COLOUR_ATTRS, device_type=269)])
    assert all(claims(dev).values())


def test_old_all_true_props_with_ct_only_evidence_are_downgraded_once(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(None))
    dev.pluginProps = {**dev.pluginProps, **ALL_TRUE}   # what a pre-#445 plugin wrote
    ds.reconcile_all([lamp(KAJPLATS_ATTRS)])
    assert claims(dev) == {"SupportsColor": True, "SupportsRGB": False,
                           "SupportsWhite": True, "SupportsWhiteTemperature": True}
    calls = forbid_replace(dev)
    ds.reconcile_all([lamp(KAJPLATS_ATTRS)])
    assert calls == []


def test_old_all_true_props_with_colour_only_evidence_lose_white_temperature(ds, indigo_env):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(None, device_type=269))
    dev.pluginProps = {**dev.pluginProps, **ALL_TRUE}
    ds.reconcile_all([lamp(COLOUR_ONLY_ATTRS, device_type=269)])
    assert claims(dev) == {"SupportsColor": True, "SupportsRGB": True,
                           "SupportsWhite": False, "SupportsWhiteTemperature": False}


@pytest.mark.parametrize("unknown", [None, [], ["not-an-id"]])
def test_unknown_evidence_never_strips_a_working_colour_lamp(ds, indigo_env, unknown):
    _indigo, devices = indigo_env
    dev = created(ds, devices, lamp(FULL_COLOUR_ATTRS, device_type=269))
    before = dict(dev.pluginProps)
    calls = forbid_replace(dev)
    ds.reconcile_all([lamp(unknown, device_type=269)])
    assert calls == []
    assert dev.pluginProps == before


def test_a_failing_props_replace_is_logged_and_does_not_stop_other_devices(ds, indigo_env, mock_logger):
    _indigo, devices = indigo_env
    first = created(ds, devices, lamp(None, node_id=0x50), "A")
    second = created(ds, devices, lamp(None, node_id=0x51), "B")

    def boom(_props):
        raise RuntimeError("props API down")

    first.replacePluginPropsOnServer = boom
    ds.reconcile_all([lamp(KAJPLATS_ATTRS, node_id=0x50), lamp(KAJPLATS_ATTRS, node_id=0x51)])
    assert not any(claims(first).values())
    assert claims(second)["SupportsWhiteTemperature"] is True
    assert any("could not re-assert capability props" in call[0][0] for call in mock_logger.warning.call_args_list)


# ---------------------------------------------------------------- actions
def dev_with(**props):
    return SimpleNamespace(name="Lamp", pluginProps={"nodeId": "9", "endpointId": "1", **props}, states={})


def set_colour(dev, mock_indigo_base, **values):
    import indigo
    action = SimpleNamespace(deviceAction=indigo.kDeviceAction.SetColorLevels, actionValue=values)
    return ColorControlHandler().handle_indigo_action(dev, action)


def test_rgb_on_a_lamp_without_colour_is_refused_and_logged(mock_indigo_base, caplog):
    ct_only = dev_with(SupportsColor=True, SupportsWhite=True, SupportsWhiteTemperature=True)
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        result = set_colour(ct_only, mock_indigo_base, redLevel=100, greenLevel=0, blueLevel=0)
    assert isinstance(result, NothingSentLogged) and result == []
    assert 'does not report colour' in caplog.text


def test_white_temperature_on_a_lamp_without_ct_is_refused_and_logged(mock_indigo_base, caplog):
    colour_only = dev_with(SupportsColor=True, SupportsRGB=True)
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        assert isinstance(set_colour(colour_only, mock_indigo_base, whiteTemperature=2700), NothingSentLogged)
        assert isinstance(set_colour(colour_only, mock_indigo_base, whiteLevel=40), NothingSentLogged)
    assert 'does not report white temperature' in caplog.text


def test_a_plain_dimmer_refuses_every_colour_action(mock_indigo_base):
    plain = dev_with()
    assert isinstance(set_colour(plain, mock_indigo_base, whiteTemperature=2700), NothingSentLogged)
    assert isinstance(set_colour(plain, mock_indigo_base, redLevel=100), NothingSentLogged)


def test_a_ct_only_lamp_still_takes_white_temperature_and_brightness(mock_indigo_base):
    ct_only = dev_with(SupportsColor=True, SupportsWhite=True, SupportsWhiteTemperature=True)
    cmd = set_colour(ct_only, mock_indigo_base, whiteTemperature=2700, redLevel=0, greenLevel=0, blueLevel=0)
    assert cmd.command == "MoveToColorTemperature"
    import indigo
    on = ColorControlHandler().handle_indigo_action(
        ct_only, SimpleNamespace(deviceAction=indigo.kDeviceAction.TurnOn))
    assert on.command == "On"


def test_hue_report_on_a_lamp_without_rgb_states_writes_nothing():
    plain = SimpleNamespace(states={"brightnessLevel": 0})
    assert ColorControlHandler().on_attribute_update(plain, 0x0000, 85) == {}
    assert ColorControlHandler().on_attribute_update(
        SimpleNamespace(states={"colorX": 0, "colorY": 0}), 0x0003, 30000) == {"colorX": 30000, "colorY": 0}


def test_white_temperature_sent_together_with_rgb_is_still_refused_without_ct(mock_indigo_base, caplog):
    """The combined request takes a different branch from the white-only one (review of #446)."""
    for dev in (dev_with(SupportsColor=True, SupportsRGB=True), dev_with()):
        with caplog.at_level(logging.WARNING, logger="Plugin"):
            result = set_colour(dev, mock_indigo_base, whiteTemperature=2700, redLevel=50)
        assert isinstance(result, NothingSentLogged)
    assert 'does not report white temperature' in caplog.text


class _EchoDev(SimpleNamespace):
    """A device that, like Indigo, rejects a write to a state it does not have."""

    def updateStateOnServer(self, key, value=None, clearErrorState=True):  # noqa: N802,N803
        if key not in self.states:
            self.rejected.append(key)
            raise ValueError(f"state {key} is not declared")
        self.states[key] = value


def _echo_dev(states, **props):
    return _EchoDev(name="Lamp", id=1, rejected=[], states=dict(states),
                    pluginProps={"nodeId": "9", "endpointId": "1", **props})


def test_the_echo_never_writes_a_colour_channel_the_lamp_does_not_have(mock_indigo_base):
    """A CT-only lamp has no RGB channels and a colour-only lamp no whiteLevel: the optimistic
    echo must skip them rather than be refused by Indigo on every command."""
    ct_only = _echo_dev({"whiteLevel": 0, "whiteTemperature": 2700},
                        SupportsColor=True, SupportsWhite=True, SupportsWhiteTemperature=True)
    assert not isinstance(set_colour(ct_only, mock_indigo_base, whiteTemperature=3000, whiteLevel=40),
                          NothingSentLogged)
    assert ct_only.rejected == [] and ct_only.states["whiteLevel"] == 40

    colour_only = _echo_dev({"redLevel": 0, "greenLevel": 0, "blueLevel": 0}, SupportsColor=True, SupportsRGB=True)
    assert not isinstance(set_colour(colour_only, mock_indigo_base, redLevel=100), NothingSentLogged)
    assert colour_only.rejected == []
