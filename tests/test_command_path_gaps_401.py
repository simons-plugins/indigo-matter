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


def _dev(name="Garden Valve"):
    d = SimpleNamespace(name=name, id=3, pluginProps={"nodeId": "5", "endpointId": "1"}, errorState="")
    d.error = None
    d.setErrorStateOnServer = lambda v: setattr(d, "error", v)
    return d


def _action(mock_indigo_base, device_action="Toggle", thermostat_action=None):
    return SimpleNamespace(
        deviceAction=getattr(mock_indigo_base.kDeviceAction, device_action),
        thermostatAction=(getattr(mock_indigo_base.kThermostatAction, thermostat_action)
                          if thermostat_action else None),
        actionValue=None)


def _fatal_send(plug):
    """Sending is fatal: a path that must not reach Matter proves it by not raising."""
    plug._send_matter_command = Mock(side_effect=AssertionError("a command was sent"))


def _logged(plug, level):
    return [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0] for c in getattr(plug.logger, level).call_args_list]


# ---------------------------------------------------------------------------
# 1. an action nothing handled is said out loud, once
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [None, []])
def test_unhandled_action_warns_once_and_sends_nothing(plug, mock_indigo_base, answer):
    plug.device_sync.build_command.return_value = answer
    _fatal_send(plug)
    dev = _dev()
    plug.actionControlDevice(_action(mock_indigo_base, "SetColorLevels"), dev)
    warnings = _logged(plug, "warning")
    assert len(warnings) == 1
    assert warnings[0].startswith('"Garden Valve" does not support ')
    assert warnings[0].endswith("; nothing was sent")
    assert "SetColorLevels" in warnings[0]
    assert dev.error is None
    plug.logger.error.assert_not_called()


def test_thermostat_unhandled_action_names_the_thermostat_action(plug, mock_indigo_base):
    plug.device_sync.build_command.return_value = None
    _fatal_send(plug)
    plug.actionControlThermostat(
        _action(mock_indigo_base, "Toggle", thermostat_action="SetFanMode"), _dev("Hall Stat"))
    (line,) = _logged(plug, "warning")
    assert line.startswith('"Hall Stat" does not support ') and "SetFanMode" in line


def test_a_sent_command_adds_no_unsupported_line(plug, mock_indigo_base):
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(return_value=True)
    plug.actionControlDevice(_action(mock_indigo_base), _dev())
    plug._send_matter_command.assert_called_once()
    plug.logger.warning.assert_not_called()


def test_valve_toggle_with_unknown_state_gives_exactly_one_line(plug, mock_indigo_base, caplog):
    """The valve already says why it sent nothing; the generic line must not repeat it."""
    from matter_handlers import base
    from matter_handlers.valve import ValveHandler
    base.TOGGLE_FALLBACK_WARNED.clear()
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
    assert "does not support" not in loud[0].getMessage()
    assert "no usable on/off state" in loud[0].getMessage()
    base.TOGGLE_FALLBACK_WARNED.clear()


def test_valve_repeat_press_still_one_line(plug, mock_indigo_base, caplog):
    from matter_handlers import base
    from matter_handlers.valve import ValveHandler
    base.TOGGLE_FALLBACK_WARNED.clear()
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
    assert len(loud) == 1 and "does not support" not in loud[0].getMessage()
    base.TOGGLE_FALLBACK_WARNED.clear()


# ---------------------------------------------------------------------------
# 2. a command that cannot be built is reported, not thrown at Indigo
# ---------------------------------------------------------------------------
CALLBACKS = ["actionControlDevice", "actionControlThermostat"]


@pytest.mark.parametrize("callback", CALLBACKS)
@pytest.mark.parametrize("missing", ["nodeId", "endpointId"])
def test_unreconciled_device_is_a_plain_error_not_a_traceback(plug, mock_indigo_base, callback, missing):
    plug.device_sync.build_command.side_effect = KeyError(missing)
    _fatal_send(plug)
    dev = _dev("New Lamp")
    getattr(plug, callback)(_action(mock_indigo_base, "TurnOn"), dev)   # must not raise
    (line,) = _logged(plug, "error")
    assert line.startswith('"New Lamp"') and "no Matter node/endpoint yet" in line
    assert "TurnOn" in line
    assert "exc_info" not in plug.logger.error.call_args.kwargs or not plug.logger.error.call_args.kwargs["exc_info"]


@pytest.mark.parametrize("callback", CALLBACKS)
def test_any_other_build_failure_is_an_error_with_the_traceback(plug, mock_indigo_base, callback):
    plug.device_sync.build_command.side_effect = ValueError("invalid literal for int()")
    _fatal_send(plug)
    getattr(plug, callback)(_action(mock_indigo_base, "SetBrightness"), _dev("Hall Fan"))
    (line,) = _logged(plug, "error")
    assert line.startswith('"Hall Fan"') and "SetBrightness" in line and "invalid literal" in line
    assert plug.logger.error.call_args.kwargs.get("exc_info") is True


@pytest.mark.parametrize("callback", CALLBACKS)
def test_an_unrelated_keyerror_is_not_called_unreconciled(plug, mock_indigo_base, callback):
    plug.device_sync.build_command.side_effect = KeyError("somethingElse")
    _fatal_send(plug)
    getattr(plug, callback)(_action(mock_indigo_base, "TurnOn"), _dev())
    (line,) = _logged(plug, "error")
    assert "no Matter node/endpoint yet" not in line
    assert plug.logger.error.call_args.kwargs.get("exc_info") is True


def test_a_failure_while_sending_is_still_the_senders_business(plug, mock_indigo_base):
    """Only BUILDING is guarded here: a send failure keeps its own handling (and flag)."""
    plug.device_sync.build_command.return_value = "cmd"
    plug._send_matter_command = Mock(side_effect=RuntimeError("send path bug"))
    with pytest.raises(RuntimeError):
        plug.actionControlDevice(_action(mock_indigo_base), _dev())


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
    """The device refuses, yet already holds the value: that is success, not failure."""
    from device_settings import apply_setting
    ok, _message = asyncio.run(apply_setting(_Client(REFUSED, 30), 56, 1, _plan(30), sleep=_no_sleep))
    assert ok is True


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
    assert ok is False and "classifier bug" not in message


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


def test_beep_is_an_info_line_naming_the_device(plug, mock_indigo_base):
    action = SimpleNamespace(deviceAction=mock_indigo_base.kUniversalAction.Beep)
    plug.actionControlUniversal(action, _dev("Hall Plug"))
    (line,) = _logged(plug, "info")
    assert line.startswith('"Hall Plug"') and "Beep" in line and "ignored" in line
    plug.logger.debug.assert_not_called()
