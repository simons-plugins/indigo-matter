"""Issue #384: lock, fan and valve Toggle read the shown state as a real bool.

#367 made on/off Toggle resolve through ``toggle_command_name``, which trusts only
a real ``bool``. The fan, lock and valve paths used truthiness instead, so a
state of ``"false"`` counted as on. They now share ``shown_on_state``. The safe
fallback differs per device, and a lock must never emit a Matter ``Toggle``
(the DoorLock cluster has none).
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from matter_handlers import base
from matter_handlers.base import NothingSentLogged
from matter_handlers.door_lock import DoorLockHandler
from matter_handlers.thermostat import FanControlHandler
from matter_handlers.valve import ValveHandler

PROPS = {"nodeId": "50", "endpointId": "1"}


class _Raises:
    """A device whose onState property blows up when read."""
    pluginProps = PROPS
    id = 9
    name = "Broken"
    deviceTypeId = "matterFan"

    @property
    def onState(self):  # noqa: N802
        raise RuntimeError("state read blew up")


def _dev(on_state, type_id="matterFan"):
    return SimpleNamespace(id=9, name="Thing", pluginProps=PROPS, deviceTypeId=type_id,
                           onState=on_state, brightness=0)


# Non-bool values are never trusted: "false" and 1 are what truthiness gets wrong, 0 and None
# are here so a falsy value is not mistaken for a real "off".
BAD_STATES = [
    pytest.param(lambda: _dev("false"), id="string-false"),
    pytest.param(lambda: _dev(1), id="int-1"),
    pytest.param(lambda: _dev(0), id="int-0"),
    pytest.param(lambda: _dev(None), id="none"),
    pytest.param(lambda: _Raises(), id="raising-property"),
]


@pytest.fixture(autouse=True)
def _fresh_warning_memory():
    base.TOGGLE_FALLBACK_WARNED.clear()
    yield
    base.TOGGLE_FALLBACK_WARNED.clear()


def _toggle(handler, dev, mock_indigo_base):
    return handler.handle_indigo_action(
        dev, SimpleNamespace(deviceAction=mock_indigo_base.kDeviceAction.Toggle))


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


# --- lock: a non-bool state must LOCK, never unlock, never a Matter Toggle ----
@pytest.mark.parametrize("make", BAD_STATES)
def test_lock_toggle_with_unusable_state_sends_lockdoor(mock_indigo_base, caplog, make):
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        cmd = _toggle(DoorLockHandler(), make(), mock_indigo_base)
    assert cmd.command == "LockDoor"
    (message,) = _warnings(caplog)
    assert "LockDoor was sent" in message
    assert "Matter Toggle" not in message  # the warning must not claim a Toggle went out


def test_lock_toggle_real_bools_still_resolve(mock_indigo_base, caplog):
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        assert _toggle(DoorLockHandler(), _dev(True), mock_indigo_base).command == "UnlockDoor"
        assert _toggle(DoorLockHandler(), _dev(False), mock_indigo_base).command == "LockDoor"
    assert not _warnings(caplog)


def test_lock_toggle_warns_once_per_device(mock_indigo_base, caplog):
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        for _ in range(3):
            _toggle(DoorLockHandler(), _dev("false"), mock_indigo_base)
    assert len(_warnings(caplog)) == 1


# --- fan: not a real bool keeps the not-on branch, i.e. switch it on ----------
@pytest.mark.parametrize("make", BAD_STATES)
def test_fan_toggle_with_unusable_state_takes_the_turn_on_branch(mock_indigo_base, caplog, make):
    turn_on = FanControlHandler().handle_indigo_action(
        _dev(False), SimpleNamespace(deviceAction=mock_indigo_base.kDeviceAction.TurnOn))
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        write = _toggle(FanControlHandler(), make(), mock_indigo_base)
    assert write == turn_on
    (message,) = _warnings(caplog)
    assert "the fan was switched on" in message


def test_fan_toggle_real_true_writes_off_and_never_warns(mock_indigo_base, caplog):
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        write = _toggle(FanControlHandler(), _dev(True), mock_indigo_base)
    assert write.value == 0
    assert not _warnings(caplog)


# --- valve: never guess a valve's direction from a state we cannot read -------
@pytest.mark.parametrize("make", BAD_STATES)
def test_valve_toggle_with_unusable_state_sends_nothing(mock_indigo_base, caplog, make):
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        assert isinstance(_toggle(ValveHandler(), make(), mock_indigo_base), NothingSentLogged)  # already logged (#401)
    (message,) = _warnings(caplog)
    assert "no command was sent" in message


def test_valve_toggle_missing_state_sends_nothing(mock_indigo_base):
    class NoState:
        pluginProps = PROPS
    assert isinstance(_toggle(ValveHandler(), NoState(), mock_indigo_base), NothingSentLogged)  # already logged (#401)


@pytest.mark.parametrize("shown, expected", [(True, "Close"), (False, "Open")])
def test_valve_toggle_real_bools_resolve(mock_indigo_base, shown, expected):
    assert _toggle(ValveHandler(), _dev(shown), mock_indigo_base).command == expected


# --- the warn-once memory resets, and a refused valve press is never silent ---
def test_a_real_bool_resets_the_warning_so_a_later_bad_episode_warns_again(mock_indigo_base, caplog):
    dev = _dev("false")
    with caplog.at_level(logging.WARNING, logger="Plugin"):
        _toggle(FanControlHandler(), dev, mock_indigo_base)
        _toggle(FanControlHandler(), dev, mock_indigo_base)
        assert len(_warnings(caplog)) == 1
        dev.onState = True                      # state recovered
        _toggle(FanControlHandler(), dev, mock_indigo_base)
        dev.onState = "false"                   # a second, separate episode
        _toggle(FanControlHandler(), dev, mock_indigo_base)
    assert len(_warnings(caplog)) == 2


def test_every_refused_valve_toggle_is_logged_first_warning_then_info(mock_indigo_base, caplog):
    dev = _dev(None)
    with caplog.at_level(logging.INFO, logger="Plugin"):
        for _ in range(3):
            assert isinstance(_toggle(ValveHandler(), dev, mock_indigo_base), NothingSentLogged)  # already logged (#401)
    levels = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert [lvl for lvl, _ in levels] == [logging.WARNING, logging.INFO, logging.INFO]
    assert levels[1][1] == 'Toggle on "Thing" was not sent, its on/off state is still unusable'


def test_lock_and_fan_repeats_stay_silent_because_they_send_a_command(mock_indigo_base, caplog):
    with caplog.at_level(logging.INFO, logger="Plugin"):
        for handler in (DoorLockHandler(), FanControlHandler()):
            base.TOGGLE_FALLBACK_WARNED.clear()
            for _ in range(3):
                _toggle(handler, _dev("false"), mock_indigo_base)
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.WARNING]
