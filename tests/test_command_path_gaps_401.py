"""Command-path gaps (issue #401): an action nobody handled, a command that could not be
built, a refusal whose Matter status was dropped, and two skips that were too quiet.

Each test is phrased as "when could this go wrong and look fine?": a press that vanished,
a traceback instead of a device-named line, a refusal reported as a generic mismatch.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from conftest import _IndigoDict
import protocol
from protocol import ProtocolError
from matter_handlers import base
from matter_handlers.base import NothingSentLogged


@pytest.fixture
def plugin_mod(mock_indigo_base):
    import plugin as plugin_module
    importlib.reload(plugin_module)
    return plugin_module


@pytest.fixture
def plug(plugin_mod):
    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.logger = Mock()
    p.runtime = None
    p.matter = None
    p.device_sync = Mock()
    p.pluginPrefs = _IndigoDict({})
    return p


def _dev(name="Garden Valve", type_id=None):
    d = SimpleNamespace(name=name, id=3, pluginProps={"nodeId": "5", "endpointId": "1"}, errorState="")
    if type_id:
        d.deviceTypeId = type_id
    d.error = None
    d.setErrorStateOnServer = lambda v: setattr(d, "error", v)
    return d


def _action(mock_indigo_base, device_action="Toggle", thermostat_action=None):
    return SimpleNamespace(
        deviceAction=getattr(mock_indigo_base.kDeviceAction, device_action),
        thermostatAction=(getattr(mock_indigo_base.kThermostatAction, thermostat_action)
                          if thermostat_action else None),
        actionValue=None)


def _named(name):
    """An action enum value as Indigo 2026.1 shows it: ``.name`` and ``str()`` both give ``TurnOn``."""
    return SimpleNamespace(name=name)


def _fatal_send(plug):
    """Sending is fatal: a path that must not reach Matter proves it by not raising."""
    plug._send_matter_command = Mock(side_effect=AssertionError("a command was sent"))


def _fatal_build(plug):
    plug.device_sync.build_command.side_effect = AssertionError("build_command was called")


def _logged(plug, level):
    return [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0] for c in getattr(plug.logger, level).call_args_list]


@pytest.fixture
def toggle_memory():
    """The valve's once-per-device warning memory, cleaned even when an assert fails."""
    base.TOGGLE_FALLBACK_WARNED.clear()
    yield
    base.TOGGLE_FALLBACK_WARNED.clear()


@pytest.fixture
def real_sync(plugin_mod):
    """A REAL DeviceSync with the real handler registry, wired into the plugin."""
    from matter_handlers.registry import HandlerRegistry
    return plugin_mod.DeviceSync(HandlerRegistry(), Mock())


# ---------------------------------------------------------------------------
# 1. an action nothing handled is said out loud, once
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [None, []])
def test_unhandled_action_warns_once_and_sends_nothing(plug, answer):
    plug.device_sync.build_command.return_value = answer
    _fatal_send(plug)
    dev = _dev()
    plug.actionControlDevice(SimpleNamespace(deviceAction=_named("SetColorLevels")), dev)
    assert _logged(plug, "warning") == [
        '"Garden Valve": the Matter plugin has no command for SetColorLevels on this device; nothing was sent']
    assert dev.error is None
    plug.logger.error.assert_not_called()


@pytest.mark.parametrize("answer", [None, []])
def test_thermostat_unhandled_action_names_the_thermostat_action(plug, answer):
    plug.device_sync.build_command.return_value = answer
    _fatal_send(plug)
    plug.actionControlThermostat(
        SimpleNamespace(thermostatAction=_named("SetFanMode"), deviceAction=None), _dev("Hall Stat"))
    assert _logged(plug, "warning") == [
        '"Hall Stat": the Matter plugin has no command for SetFanMode on this device; nothing was sent']


def test_action_name_falls_back_to_str_when_the_value_has_no_name(plug):
    class Bare:
        def __str__(self):
            return "Toggle"
    plug.device_sync.build_command.return_value = None
    plug.actionControlDevice(SimpleNamespace(deviceAction=Bare()), _dev())
    (line,) = _logged(plug, "warning")
    assert "no command for Toggle on" in line


def test_action_name_without_any_action_attribute_is_not_the_word_none(plug):
    plug.device_sync.build_command.return_value = None
    plug.actionControlDevice(SimpleNamespace(), _dev())
    (line,) = _logged(plug, "warning")
    assert line == ('"Garden Valve": the Matter plugin has no command for that action on this '
                    "device; nothing was sent")


def test_a_sent_command_adds_no_unsupported_line(plug, mock_indigo_base):
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(return_value=True)
    plug.actionControlDevice(_action(mock_indigo_base), _dev())
    plug._send_matter_command.assert_called_once()
    plug.logger.warning.assert_not_called()


def test_real_handler_with_no_command_for_the_action_warns(plug, real_sync, mock_indigo_base):
    """The real relay handler answers None for a colour action: the real path says so."""
    plug.device_sync = real_sync
    _fatal_send(plug)
    plug.actionControlDevice(SimpleNamespace(deviceAction=_named("SetColorLevels")),
                             _dev("Plain Switch", "matterRelay"))
    (line,) = _logged(plug, "warning")
    assert "no command for SetColorLevels" in line


def test_valve_toggle_with_unknown_state_gives_exactly_one_line(plug, mock_indigo_base, caplog, toggle_memory):
    """The valve already says why it sent nothing; the generic line must not repeat it."""
    from matter_handlers.valve import ValveHandler
    plug.logger = logging.getLogger("Plugin")
    handler = ValveHandler()
    plug.device_sync.build_command.side_effect = lambda dev, action: handler.handle_indigo_action(dev, action)
    _fatal_send(plug)
    dev = _dev()
    dev.onState = None   # unknown
    with caplog.at_level(logging.DEBUG, logger="Plugin"):
        plug.actionControlDevice(_action(mock_indigo_base, "Toggle"), dev)
    loud = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(loud) == 1
    assert "the Matter plugin has no command" not in loud[0].getMessage()
    assert "no usable on/off state" in loud[0].getMessage()
    assert dev.error is None


def test_valve_repeat_press_still_one_line(plug, mock_indigo_base, caplog, toggle_memory):
    from matter_handlers.valve import ValveHandler
    plug.logger = logging.getLogger("Plugin")
    handler = ValveHandler()
    plug.device_sync.build_command.side_effect = lambda dev, action: handler.handle_indigo_action(dev, action)
    _fatal_send(plug)
    dev = _dev()
    dev.onState = None
    plug.actionControlDevice(_action(mock_indigo_base, "Toggle"), dev)
    with caplog.at_level(logging.DEBUG, logger="Plugin"):
        caplog.clear()
        plug.actionControlDevice(_action(mock_indigo_base, "Toggle"), dev)
    loud = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(loud) == 1 and "the Matter plugin has no command" not in loud[0].getMessage()


# ---------------------------------------------------------------------------
# 2. a device that is not set up yet: checked BEFORE building, whatever its props look like
# ---------------------------------------------------------------------------
CALLBACKS = ["actionControlDevice", "actionControlThermostat"]
NOT_SET_UP = pytest.param({}, id="missing"), pytest.param({"nodeId": "", "endpointId": "1"}, id="empty-nodeId"), \
    pytest.param({"nodeId": "5", "endpointId": ""}, id="empty-endpointId"), \
    pytest.param({"nodeId": "5"}, id="no-endpointId"), pytest.param({"nodeId": None, "endpointId": "1"}, id="none")


@pytest.mark.parametrize("callback", CALLBACKS)
@pytest.mark.parametrize("props", NOT_SET_UP)
def test_unreconciled_device_is_a_plain_error_and_never_reaches_build_command(plug, callback, props):
    _fatal_build(plug)
    _fatal_send(plug)
    dev = _dev("New Lamp")
    dev.pluginProps = props
    action = SimpleNamespace(deviceAction=_named("TurnOn"), thermostatAction=_named("SetFanMode"))
    getattr(plug, callback)(action, dev)   # must not raise
    (line,) = _logged(plug, "error")
    expected_action = "SetFanMode" if callback == "actionControlThermostat" else "TurnOn"
    assert line == (f'"New Lamp": {expected_action} was not sent: the device has not been set up '
                    "against a Matter node yet")
    assert dev.error is None          # a skip, like the not-started skip: no error state
    assert "exc_info" not in plug.logger.error.call_args.kwargs


def test_endpoint_zero_is_a_set_up_device(plug):
    """Endpoint 0 (as the string base_props writes) is real, not 'missing'."""
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(return_value=True)
    dev = _dev()
    dev.pluginProps = {"nodeId": "5", "endpointId": "0"}
    plug.actionControlDevice(SimpleNamespace(deviceAction=_named("TurnOn")), dev)
    plug._send_matter_command.assert_called_once()


@pytest.mark.parametrize("props", [pytest.param(_IndigoDict(), id="indigo-dict-missing"),
                                   pytest.param(_IndigoDict({"nodeId": "", "endpointId": "1"}), id="indigo-dict-empty")])
def test_real_handler_with_an_unreconciled_device_says_not_set_up(plug, real_sync, props):
    """Through the REAL DeviceSync and relay handler: without the pre-check this raised
    KeyError (missing) or ValueError from int("") (empty) inside node_endpoint."""
    plug.device_sync = real_sync
    _fatal_send(plug)
    dev = _dev("New Lamp", "matterRelay")
    dev.pluginProps = props
    plug.actionControlDevice(SimpleNamespace(deviceAction=_named("TurnOn")), dev)
    assert _logged(plug, "error") == [
        '"New Lamp": TurnOn was not sent: the device has not been set up against a Matter node yet']


# ---------------------------------------------------------------------------
# 3. no handler for the device type is a different, honest line
# ---------------------------------------------------------------------------
def test_real_build_command_raises_for_a_device_type_without_a_handler(real_sync, plugin_mod):
    dev = _dev(type_id="matterSomethingNew")
    with pytest.raises(plugin_mod.NoHandlerForDevice) as exc:
        real_sync.build_command(dev, SimpleNamespace(deviceAction=_named("TurnOn")))
    assert exc.value.type_id == "matterSomethingNew"


@pytest.mark.parametrize("callback", CALLBACKS)
def test_no_handler_is_an_error_naming_the_device_type(plug, real_sync, callback):
    plug.device_sync = real_sync
    _fatal_send(plug)
    dev = _dev("Odd Thing", "matterSomethingNew")
    getattr(plug, callback)(SimpleNamespace(deviceAction=_named("TurnOn"), thermostatAction=_named("SetFanMode")), dev)
    assert _logged(plug, "error") == [
        '"Odd Thing": the Matter plugin has no handler for device type matterSomethingNew; nothing was sent']
    plug.logger.warning.assert_not_called()
    assert dev.error is None


# ---------------------------------------------------------------------------
# 4. any other build failure is reported AND marks the device
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("callback", CALLBACKS)
def test_any_other_build_failure_is_an_error_with_the_traceback_and_marks_the_device(plug, callback):
    plug.device_sync.build_command.side_effect = ValueError("invalid literal for int()")
    _fatal_send(plug)
    dev = _dev("Hall Fan")
    getattr(plug, callback)(SimpleNamespace(deviceAction=_named("SetBrightness"),
                                            thermostatAction=_named("SetBrightness")), dev)
    (line,) = _logged(plug, "error")
    assert line == ('"Hall Fan": could not build the Matter command for SetBrightness: '
                    "invalid literal for int()")
    assert plug.logger.error.call_args.kwargs.get("exc_info") is True
    assert dev.error == "cmd failed"


def test_a_failure_to_mark_the_device_cannot_escape(plug):
    plug.device_sync.build_command.side_effect = ValueError("boom")
    dev = _dev()

    def refuse(_value):
        raise RuntimeError("indigo said no")
    dev.setErrorStateOnServer = refuse
    plug.actionControlDevice(SimpleNamespace(deviceAction=_named("TurnOn")), dev)   # must not raise
    assert "could not build" in _logged(plug, "error")[0]
    assert "indigo said no" in _logged(plug, "warning")[0]


def test_the_real_handler_failing_on_a_bad_value_marks_the_device(plug, real_sync, mock_indigo_base):
    plug.device_sync = real_sync
    _fatal_send(plug)
    dev = _dev("Hall Fan", "matterFan")
    action = SimpleNamespace(deviceAction=mock_indigo_base.kDeviceAction.SetBrightness, actionValue="not a number")
    plug.actionControlDevice(action, dev)
    assert dev.error == "cmd failed"
    assert "could not build" in _logged(plug, "error")[0]


def test_a_failure_while_sending_is_still_the_senders_business(plug, mock_indigo_base):
    """Only BUILDING is guarded here: a send failure keeps its own handling (and flag)."""
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(side_effect=RuntimeError("send path bug"))
    with pytest.raises(RuntimeError):
        plug.actionControlDevice(_action(mock_indigo_base), _dev())


# ---------------------------------------------------------------------------
# 5. thermostat status requests refresh the node, anything else unsupported still warns
# ---------------------------------------------------------------------------
REQUESTS = ["RequestStatusAll", "RequestMode", "RequestEquipmentState", "RequestTemperatures",
            "RequestHumidities", "RequestDeadbands", "RequestSetpoints"]


@pytest.mark.parametrize("name", REQUESTS)
def test_thermostat_request_actions_refresh_the_node(plug, mock_indigo_base, name):
    _fatal_build(plug)
    _fatal_send(plug)
    plug._refresh_node = Mock()
    dev = _dev("Hall Stat")
    plug.actionControlThermostat(_action(mock_indigo_base, "Toggle", thermostat_action=name), dev)
    plug._refresh_node.assert_called_once_with(dev)
    plug.logger.warning.assert_not_called()


def test_a_thermostat_set_action_is_not_a_refresh(plug, mock_indigo_base):
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(return_value=True)
    plug._refresh_node = Mock()
    plug.actionControlThermostat(_action(mock_indigo_base, "Toggle", thermostat_action="SetFanMode"), _dev())
    plug._refresh_node.assert_not_called()
    plug._send_matter_command.assert_called_once()


def test_real_thermostat_handler_with_an_unsupported_non_request_action_warns(plug, real_sync):
    plug.device_sync = real_sync
    plug._refresh_node = Mock()
    _fatal_send(plug)
    action = SimpleNamespace(thermostatAction=_named("SomeFutureAction"), deviceAction=None)
    plug.actionControlThermostat(action, _dev("Hall Stat", "matterThermostat"))
    assert _logged(plug, "warning") == [
        '"Hall Stat": the Matter plugin has no command for SomeFutureAction on this device; nothing was sent']
    plug._refresh_node.assert_not_called()


# ---------------------------------------------------------------------------
# 3. ProtocolError carries the Matter status
# ---------------------------------------------------------------------------
def test_protocol_error_message_has_the_matter_status():
    exc = ProtocolError(7, "write failed", status=136, cluster_status=2)
    assert str(exc) == "matter-server error 7: write failed (Matter status 136, cluster status 2)"


def test_protocol_error_status_zero_is_still_shown():
    assert str(ProtocolError(7, "x", status=0)) == "matter-server error 7: x (Matter status 0)"


def test_protocol_error_cluster_status_alone():
    assert str(ProtocolError(7, "x", cluster_status=5)) == "matter-server error 7: x (Matter cluster status 5)"


def test_protocol_error_without_status_is_unchanged():
    assert str(ProtocolError(50, "boom")) == "matter-server error 50: boom"
    assert str(ProtocolError(50, "", reason="timeout")) == "matter-server error 50: timeout"


# ---------------------------------------------------------------------------
# 4. the settings path reports what the device answered; the read-back still decides
# ---------------------------------------------------------------------------
def _settings_bits():
    from device_settings import apply_setting, PlannedWrite
    from matter_handlers import settings as hs
    return apply_setting, PlannedWrite, hs


class _Client:
    def __init__(self, write_result, read_value):
        self.write_result = write_result
        self.read_value = read_value
        self.writes = 0

    async def write(self, write, timeout=None):
        self.writes += 1
        return self.write_result

    async def read(self, node_id, endpoint, cluster, attribute, timeout=None):
        return self.read_value


async def _no_sleep(_delay):
    return None


def _plan(value=30):
    from test_device_settings import _setting
    from device_settings import PlannedWrite
    return PlannedWrite(_setting("holdTime"), value, 10)


REFUSED = [{"Path": {"EndpointId": 1, "ClusterId": 6, "AttributeId": 0}, "Status": 136}]
ACCEPTED = [{"Path": {}, "Status": 0}]


def test_refused_write_reports_what_the_device_answered():
    from device_settings import apply_setting
    causes = []
    ok, message = asyncio.run(apply_setting(_Client(REFUSED, 10), 56, 1, _plan(), sleep=_no_sleep,
                                            on_cause=causes.append))
    assert ok is False
    assert "Status 136" in message and "refused" in message
    assert causes and "Status 136" in causes[0] and ";" not in causes[0]


def test_refusal_is_not_retried():
    from device_settings import apply_setting
    client = _Client(REFUSED, 10)
    asyncio.run(apply_setting(client, 56, 1, _plan(), sleep=_no_sleep))
    assert client.writes == 1


def test_read_back_stays_the_authority_over_a_refusal():
    """The device refuses, yet already holds the value: that is success, and the message says so."""
    from device_settings import apply_setting
    ok, message = asyncio.run(apply_setting(_Client(REFUSED, 30), 56, 1, _plan(30), sleep=_no_sleep))
    assert ok is True
    assert message.endswith("(the device answered the write with a refusal, Status 136; it already held this value).")
    assert message.startswith("Hold time is now ") or " is now " in message


def test_a_refusal_with_a_null_read_back_says_the_write_itself_was_refused():
    """Not a plain mismatch (nothing readable to compare): the refusal is stated, and kept in the cause."""
    from device_settings import apply_setting
    causes = []
    ok, message = asyncio.run(apply_setting(_Client(REFUSED, None), 56, 1, _plan(), sleep=_no_sleep,
                                            on_cause=causes.append))
    assert ok is False
    assert "The write itself was refused (Status 136)." in message
    assert causes and "no value" in causes[0] and "Status 136" in causes[0] and ";" not in causes[0]


def test_an_accepted_ack_with_a_wrong_read_back_is_still_a_failure():
    from device_settings import apply_setting
    ok, message = asyncio.run(apply_setting(_Client(ACCEPTED, 10), 56, 1, _plan(), sleep=_no_sleep))
    assert ok is False
    assert "Status" not in message and "refused the write" not in message


def test_a_classifier_bug_cannot_change_the_settings_verdict(monkeypatch):
    from device_settings import apply_setting

    def boom(_result):
        raise RuntimeError("classifier bug")
    monkeypatch.setattr(protocol, "classify_write_result", boom)
    ok, _ = asyncio.run(apply_setting(_Client(REFUSED, 30), 56, 1, _plan(30), sleep=_no_sleep))
    assert ok is True
    ok, message = asyncio.run(apply_setting(_Client(REFUSED, 10), 56, 1, _plan(), sleep=_no_sleep))
    # same verdict, and the fault is visible instead of swallowed
    assert ok is False
    assert "The write's answer could not be checked (classifier bug)." in message


# ---------------------------------------------------------------------------
# 5. quiet skips are warnings / info, naming the device
# ---------------------------------------------------------------------------
def test_refresh_skip_when_not_started_is_a_warning(plug):
    plug.runtime = None
    plug._refresh_node(_dev("Plug"))
    (line,) = _logged(plug, "warning")
    assert line.startswith('Refresh of "Plug" was not sent') and "not started" in line
    plug.logger.debug.assert_not_called()


def test_refresh_skip_without_node_is_a_warning(plug):
    plug.runtime = Mock()
    plug.matter = Mock()
    dev = _dev("Plug")
    dev.pluginProps = {}
    plug._refresh_node(dev)
    (line,) = _logged(plug, "warning")
    assert line.startswith('Refresh of "Plug" was not sent') and "not been set up" in line
    plug.matter.interview_node.assert_not_called()


def test_beep_is_an_info_line_naming_the_device(plug):
    plug.actionControlUniversal(SimpleNamespace(deviceAction=_named("Beep")), _dev("Hall Plug"))
    assert _logged(plug, "info") == ['"Hall Plug": Beep is not supported by the Matter plugin; nothing was sent']
    plug.logger.debug.assert_not_called()


@pytest.mark.parametrize("name", ["RequestStatus", "EnergyUpdate", "EnergyReset"])
def test_handled_universal_actions_never_say_unsupported(plug, mock_indigo_base, name):
    plug._refresh_node = Mock()
    action = SimpleNamespace(deviceAction=getattr(mock_indigo_base.kUniversalAction, name))
    plug.actionControlUniversal(action, _dev("Hall Plug"))
    for level in ("info", "warning", "error", "debug"):
        assert not [l for l in _logged(plug, level) if "not supported by the Matter plugin" in l]
