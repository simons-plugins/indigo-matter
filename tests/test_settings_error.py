"""A failed setting write is recorded on the setting (the String state ``settingsError``),
never on the device error flag, which is for reachability only (owner decision, PR #388).
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

import device_settings
import protocol
from matter_handlers.settings import settings_for_type
from protocol import MatterEvent

from test_device_sync import (  # noqa: F401
    indigo_env, ds, plugin_cls, LOCK_SETTINGS_NODE,
)
from test_review_pass3 import _Matter, _run_apply, _live
from test_unread_settings import _stub, _open, _lock

# Writes to a state Devices.xml does not declare fail here as they do on a live server (#391).
pytestmark = pytest.mark.usefixtures("strict_device_states")

ARL = next(s for s in settings_for_type("matterLock") if s.key == "autoRelockTime")
WCL = next(s for s in settings_for_type("matterLock") if s.key == "wrongCodeEntryLimit")
CONNECTED = SimpleNamespace(connected=True)


class _FatalFlag:
    """Makes ``setErrorStateOnServer`` fatal: a failed setting write must never touch it."""

    def __init__(self, dev):
        self.calls = []
        real = dev.setErrorStateOnServer

        def guard(value):
            self.calls.append(value)
            raise AssertionError("a setting failure must not set the device error flag")
        dev.setErrorStateOnServer = guard
        self.real = real


def _refuse(read=30):
    return _Matter(write=RuntimeError("Write failed: CONSTRAINT_ERROR (0x87)"), read=read)


def _fail_arl(plugin_cls, ds, dev, mock_logger, value=99999, matter=None):
    stub = _stub(plugin_cls, ds, mock_logger, matter=matter or _refuse(30))
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(ARL, value, 30))
    return stub


# --- the state exists on every settings-bearing type ----------------------------

def test_every_type_with_settings_declares_the_string_state_and_the_dialog_fields():
    import xml.etree.ElementTree as ET
    from pathlib import Path
    root = ET.parse(Path(__file__).resolve().parent.parent / "indigo-matter.indigoPlugin" / "Contents"
                    / "Server Plugin" / "Devices.xml").getroot()
    seen = 0
    for device in root.findall("Device"):
        if not settings_for_type(device.get("id")):
            continue
        seen += 1
        states = {st.get("id"): st for st in device.find("States").findall("State")}
        assert "settingsError" in states, device.get("id")
        assert states["settingsError"].find("ValueType").text == "String"
        fields = {f.get("id"): f for f in device.find("ConfigUI").findall("Field")}
        assert fields["settingsErrorShown"].get("hidden") == "true"
        text = fields["settingsErrorText"]
        assert text.get("readonly") == "yes" and text.get("visibleBindingId") == "settingsErrorShown"
    assert seen == 6


# --- a failure never touches the device error flag ------------------------------

def test_a_failed_write_on_a_healthy_lock_leaves_the_flag_and_the_display_alone(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    before = (dev.states["onOffState"], dev.states["lockState"])
    fatal = _FatalFlag(dev)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    assert fatal.calls == [] and dev.errorState == ""
    assert (dev.states["onOffState"], dev.states["lockState"]) == before
    assert mock_logger.error.called                        # the ERROR line stays


def test_a_failure_while_the_device_is_unreachable_keeps_that_flag_and_still_records(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    dev.setErrorStateOnServer("unreachable")
    _fail_arl(plugin_cls, ds, dev, mock_logger,
              matter=_Matter(write=TimeoutError("timed out"), read=TimeoutError("timed out")))
    assert dev.errorState == "unreachable"
    assert dev.states["settingsError"].startswith("Auto-relock time:")


# --- what is recorded ----------------------------------------------------------

def test_the_failure_names_the_setting_and_the_cause_and_the_state_keeps_the_real_value(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    text = dev.states["settingsError"]
    assert text.startswith("Auto-relock time: the device rejected 99999")
    assert dev.states["autoRelockTime"] == 30              # the read-back value, not the request


def test_with_no_read_back_the_previous_value_is_kept_and_the_cause_is_unconfirmed(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger, value=45,
              matter=_Matter(read=TimeoutError("no answer")))
    assert dev.states["autoRelockTime"] == 30
    assert "did not confirm" in dev.states["settingsError"]


def test_a_firmware_that_acks_and_ignores_says_so(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger, value=45, matter=_Matter(read=30))
    assert dev.states["settingsError"] == "Auto-relock time: the device ignored the change (still 30 seconds)"


def test_the_write_of_the_text_is_no_clear_and_carries_an_explicit_ui_value(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    dev.setErrorStateOnServer("unreachable")
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    calls = [c for c in dev.single_key_calls if c["key"] == "settingsError"]
    assert calls and calls[-1]["clearErrorState"] is False
    assert calls[-1]["uiValue"] == calls[-1]["value"]
    assert dev.errorState == "unreachable"


# --- per setting: several failures, partial success, clearing ------------------------

def _fail(plugin_cls, ds, dev, mock_logger, setting, value, previous, matter):
    stub = _stub(plugin_cls, ds, mock_logger, matter=matter)
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(setting, value, previous))
    return stub


def test_two_failures_are_joined_and_one_settings_success_clears_only_its_own(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail(plugin_cls, ds, dev, mock_logger, ARL, 99999, 30, _refuse(30))
    _fail(plugin_cls, ds, dev, mock_logger, WCL, 200, 5, _refuse(5))
    text = dev.states["settingsError"]
    assert "Auto-relock time:" in text and "Wrong-code attempt limit:" in text and "; " in text
    ok = _Matter(read=40)
    _fail(plugin_cls, ds, dev, mock_logger, ARL, 40, 30, ok)       # succeeds
    text = dev.states["settingsError"]
    assert "Auto-relock time:" not in text and "Wrong-code attempt limit:" in text


def test_one_success_and_one_failure_in_one_save_record_only_the_failure(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail(plugin_cls, ds, dev, mock_logger, ARL, 40, 30, _Matter(read=40))
    assert dev.states["settingsError"] == ""
    _fail(plugin_cls, ds, dev, mock_logger, WCL, 200, 5, _refuse(5))
    assert dev.states["settingsError"].startswith("Wrong-code attempt limit:")
    assert dev.states["autoRelockTime"] == 40


def test_an_unrelated_state_report_does_not_clear_it(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    _live(ds, 2, attribute=0x0000)                          # a lockState report
    _live(ds, 7, attribute=0x0030)                          # another setting's reading
    assert dev.states["settingsError"].startswith("Auto-relock time:")


def test_the_device_later_reporting_the_requested_value_clears_it(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger, value=99999)
    _live(ds, 99999)
    assert dev.states["settingsError"] == ""
    assert dev.states["settingsError.ui"] == "none"


def test_after_a_restart_a_read_of_the_old_value_keeps_the_text_and_a_good_write_clears_it(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    text = dev.states["settingsError"]
    ds._failed_requests.clear()                              # a new run: memory gone, the state stays
    ds._settings_primed.clear()
    _live(ds, 30)                                            # still the old value
    assert dev.states["settingsError"] == text
    _fail(plugin_cls, ds, dev, mock_logger, ARL, 40, 30, _Matter(read=40))
    assert dev.states["settingsError"] == ""


# --- degradation ---------------------------------------------------------------

def test_a_failing_write_of_the_text_still_logs_the_original_failure_and_loses_nothing_else(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    real = dev.updateStateOnServer

    def flaky(key, *a, **kw):
        if key == "settingsError":
            raise RuntimeError("Indigo refused the text")
        return real(key, *a, **kw)

    dev.updateStateOnServer = flaky
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    assert "CONSTRAINT_ERROR" in str(mock_logger.error.call_args)   # the original, still logged
    assert dev.states["autoRelockTime"] == 30                         # the real value still recorded
    assert dev.errorState == ""



# --- the dialog ----------------------------------------------------------------

def test_the_dialog_shows_the_outstanding_failure_and_validation_strips_the_dialog_only_fields(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    stub = _fail_arl(plugin_cls, ds, dev, mock_logger)
    stub.matter = CONNECTED
    values = _open(plugin_cls, stub, dev, "matterLock")
    assert values["settingsErrorShown"] == "yes"
    assert values["settingsErrorText"] == dev.states["settingsError"]
    result = plugin_cls.validateDeviceConfigUi(stub, dict(values), "matterLock", dev.id)
    assert "settingsErrorText" not in result[1] and "settingsErrorShown" not in result[1]


def test_a_dialog_with_nothing_failed_hides_the_line(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    stub = _stub(plugin_cls, ds, mock_logger, matter=CONNECTED)
    values = _open(plugin_cls, stub, dev, "matterLock")
    assert values["settingsErrorShown"] == "no" and values["settingsErrorText"] == ""


# --- follow-ups on fe2ddd3 -----------------------------------------------------------

def test_apply_setting_itself_raising_still_records_the_failure_and_marks_the_setting_unread(
        plugin_cls, ds, indigo_env, mock_logger, monkeypatch):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    fatal = _FatalFlag(dev)

    async def boom(*a, **k):
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(device_settings, "apply_setting", boom)
    stub = _stub(plugin_cls, ds, mock_logger, matter=_refuse(30))
    import asyncio
    asyncio.run(plugin_cls._apply_setting(stub, 0x39, 1, dev.id, device_settings.PlannedWrite(ARL, 99999, 30)))
    assert dev.states["settingsError"] == "Auto-relock time: the write failed unexpectedly, see the event log"
    assert fatal.calls == [] and dev.errorState == ""
    assert not ds.setting_primed(dev.id, "autoRelockTime")          # we do not know what it holds
    assert mock_logger.exception.called                              # logged, loop not killed


def test_a_failing_failure_record_cannot_break_an_ordinary_report(ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")
    dev = devices[ds.lookup(0x39, 1)]
    ds._failed_requests[(dev.id, "autoRelockTime")] = 45
    dev.setErrorStateOnServer("unreachable")
    ds._edit_settings_error = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("lookup failed"))
    _live(ds, 45)                                                    # the very value that was asked for
    assert dev.states["autoRelockTime"] == 45                         # the report's own state landed
    assert dev.errorState == ""                                       # and the stale flag was cleared
    assert any("settings error" in str(c).lower() for c in mock_logger.warning.call_args_list)


def test_the_normal_report_path_does_no_failure_bookkeeping_when_nothing_failed(ds, indigo_env):
    _i, devices = indigo_env
    ds.create_from_raw(LOCK_SETTINGS_NODE, "Side Gate")
    dev = devices[ds.lookup(0x39, 1)]
    assert not ds._failed_requests
    worked = []
    ds._clear_satisfied_failures_unguarded = lambda *a, **k: worked.append(a)
    ds._clear_satisfied_failures(dev, [{"key": "autoRelockTime", "value": 3}])   # returns at once
    _live(ds, 90)                                                                  # and so does a report
    assert worked == []


# --- #392: a clear Indigo keeps refusing ----------------------------------------------

def _refuse_error_text(dev):
    """Make Indigo refuse every write of ``settingsError``; returns the toggle."""
    real = dev.updateStateOnServer
    refusing = {"on": True, "attempts": 0}

    def flaky(key, *a, **kw):
        if key == "settingsError" and refusing["on"]:
            refusing["attempts"] += 1
            raise RuntimeError("Indigo refused the text")
        return real(key, *a, **kw)

    dev.updateStateOnServer = flaky
    return refusing


def _clear_warnings(mock_logger):
    return [c for c in mock_logger.warning.call_args_list if "could not write state" in str(c)
            and "settingsError" in str(c)]


def test_a_clear_that_keeps_failing_warns_once_and_keeps_retrying(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)                  # request 99999 remembered
    text = dev.states["settingsError"]
    refusing = _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    for _ in range(5):
        _live(ds, 99999)                                         # the value the failed write asked for
    assert len(_clear_warnings(mock_logger)) == 1                # not five
    assert dev.states["settingsError"] == text                   # still not cleared
    assert ds._failed_requests[(dev.id, "autoRelockTime")] == 99999   # the request is kept
    assert refusing["attempts"] == 5                              # Indigo was asked on every report
    refusing["on"] = False
    _live(ds, 99999)                                             # Indigo accepts again
    assert dev.states["settingsError"] == ""
    assert not ds._failed_requests
    assert len(_clear_warnings(mock_logger)) == 1


def test_the_quiet_retries_are_debug_lines_not_lost(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    _refuse_error_text(dev)
    mock_logger.debug.reset_mock()
    for _ in range(3):
        _live(ds, 99999)
    refused = [c for c in mock_logger.debug.call_args_list if "could not write state" in str(c)]
    assert len(refused) == 2                                      # first warned, the rest are debug


def test_each_setting_on_a_device_gets_its_own_first_warning(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail(plugin_cls, ds, dev, mock_logger, ARL, 99999, 30, _refuse(30))
    _fail(plugin_cls, ds, dev, mock_logger, WCL, 200, 5, _refuse(5))
    _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    for _ in range(2):
        _live(ds, 99999)
        _live(ds, 200, attribute=0x30)
    assert len(_clear_warnings(mock_logger)) == 2


def test_a_failed_failure_record_still_warns_every_time(plugin_cls, ds, indigo_env, mock_logger):
    # Only the CLEAR is quieted; recording a failure is never suppressed.
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    ds.record_setting_failure(dev.id, ARL, 1, "a")
    ds.record_setting_failure(dev.id, ARL, 2, "b")
    assert len(_clear_warnings(mock_logger)) == 2


def test_node_replace_with_a_refused_clear_keeps_the_request_so_it_is_retried(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    refusing = _refuse_error_text(dev)
    ds._forget_settings_read(dev)                                 # node replace
    assert dev.states["settingsError"]                            # the refusal left the text
    assert ds._failed_requests[(dev.id, "autoRelockTime")] == 99999   # and the request to retry
    refusing["on"] = False
    _live(ds, 99999)
    assert dev.states["settingsError"] == ""
    assert not ds._failed_requests


def test_node_replace_with_a_good_clear_forgets_the_requests(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    ds._forget_settings_read(dev)
    assert dev.states["settingsError"] == "" and not ds._failed_requests


# --- #392: the state write after a good setting write failed --------------------------

def _fmt(call):
    return call.args[0] % call.args[1:]


def _state_write_refused(dev):
    """Indigo refuses the batch write of the ``autoRelockTime`` state (nothing is written)."""
    real = dev.updateStatesOnServer

    def flaky(kvlist, *a, **kw):
        if any(item.get("key") == "autoRelockTime" for item in kvlist):
            raise RuntimeError("Indigo refused the state")
        return real(kvlist, *a, **kw)

    dev.updateStatesOnServer = flaky


def test_a_good_write_whose_state_write_failed_marks_the_setting_unread_and_promises_nothing(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _live(ds, 30)
    assert ds.setting_primed(dev.id, "autoRelockTime")
    _state_write_refused(dev)
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=40))
    mock_logger.error.reset_mock()
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(ARL, 40, 30))
    (error,) = [_fmt(c) for c in mock_logger.error.call_args_list if "took the value" in _fmt(c)]
    assert "correct itself" not in error
    assert error.endswith("the setting is shown as not read (the dialog will not offer the old value "
                          "as current) until the device next reports it, for example after a "
                          "reconnect or a plugin restart")
    assert not ds.setting_primed(dev.id, "autoRelockTime")
    assert dev.states["autoRelockTime.ui"] == "unknown"           # the dialog will not trust the old 30


def test_marking_unread_after_a_failed_state_write_cannot_itself_escape(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _state_write_refused(dev)

    def boom(*a, **k):
        raise RuntimeError("cannot mark")

    ds.mark_setting_unread = boom
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=40))
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(ARL, 40, 30))   # must not raise
    assert any("could not mark" in str(c) for c in mock_logger.warning.call_args_list)
    assert dev.states["settingsError"] == ""                      # the rest of the path still ran


def test_a_good_write_with_a_good_state_write_does_not_mark_anything_unread(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)

    def fatal(*a, **k):
        raise AssertionError("must not be marked unread on success")

    ds.mark_setting_unread = fatal
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=40))
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(ARL, 40, 30))
    assert ds.setting_primed(dev.id, "autoRelockTime")


def test_a_later_step_failing_after_the_state_was_written_does_not_mark_unread(
        plugin_cls, ds, indigo_env, mock_logger):
    # apply_states can raise AFTER writing and priming (here: a step that follows the write).
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _live(ds, 30)

    def refuse_later_step(*_a, **_k):
        raise RuntimeError("a later step failed")

    ds._clear_satisfied_failures = refuse_later_step

    def fatal(*a, **k):
        raise AssertionError("the state was written: must not be marked unread")

    ds.mark_setting_unread = fatal
    stub = _stub(plugin_cls, ds, mock_logger, matter=_Matter(read=40))
    mock_logger.error.reset_mock()
    _run_apply(plugin_cls, stub, dev, device_settings.PlannedWrite(ARL, 40, 30))
    assert dev.states["autoRelockTime"] == 40
    (error,) = [_fmt(c) for c in mock_logger.error.call_args_list if "took the value" in _fmt(c)]
    assert "state shows it" in error and "later step" in error and "could not be updated" not in error
    assert dev.states["autoRelockTime.ui"] != "unknown"


def test_a_refusal_warns_again_after_a_clear_succeeded(plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    refusing = _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    for _ in range(3):
        _live(ds, 99999)
    assert len(_clear_warnings(mock_logger)) == 1                 # refused -> warned once
    refusing["on"] = False
    _live(ds, 99999)                                              # clear succeeds
    assert dev.states["settingsError"] == ""
    _fail_arl(plugin_cls, ds, dev, mock_logger)                   # a new failure, then a new refusal
    refusing["on"] = True
    mock_logger.warning.reset_mock()
    _live(ds, 99999)
    assert len(_clear_warnings(mock_logger)) == 1                 # warned again


def test_the_clear_warning_names_the_setting_and_says_the_retry_continues(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _fail_arl(plugin_cls, ds, dev, mock_logger)
    _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    _live(ds, 99999)
    (call,) = _clear_warnings(mock_logger)
    text = call.args[0] % call.args[1:]
    assert text.endswith("could not write state 'settingsError' while clearing the failure text of "
                         "setting 'autoRelockTime': Indigo refused the text; the clear is retried on "
                         "each matching report, and further refusals are logged at debug")


def test_the_generic_state_write_warning_is_unchanged_for_other_callers(
        plugin_cls, ds, indigo_env, mock_logger):
    _i, devices = indigo_env
    dev = _lock(ds, devices)
    _refuse_error_text(dev)
    mock_logger.warning.reset_mock()
    ds.record_setting_failure(dev.id, ARL, 1, "a")
    (call,) = _clear_warnings(mock_logger)
    assert (call.args[0] % call.args[1:]).endswith("could not write state 'settingsError': Indigo refused the text")
