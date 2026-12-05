"""Issue #248 — a standing node warning is said once, not again each time another one changes.

`_report_node_warnings` used to latch on the whole warning SET, so when any member arrived or
cleared it re-logged every member. A migrate confirmation the node keeps until it restarts was
therefore repeated whenever an unrelated warning (the churn notice) came and went. The latch
now tracks each warning: only members that were not in the previous report are said.
"""
from __future__ import annotations

import pytest

import bridge_protocol
from export_store import ExportEntry

from test_export_bridge import Harness, bridge_mod, devices, warnings_of  # noqa: F401
from test_export_failures_379 import failure, status

NOTICE = "Accessory indigo-102 is now driven by device 205"
CHURN = "a controller keeps re-subscribing (subscription churn)"
PERSIST = "could not write the endpoint map"
PREFIXED = f"{bridge_protocol.FAILED_ENDPOINT_WARNING_PREFIX} 102 (Hall Dimmer) at stage create: boom"


@pytest.fixture
def h(bridge_mod, mock_logger, devices):
    harness = Harness(bridge_mod, mock_logger, devices,
                      [ExportEntry(102, "dimmableLight"), ExportEntry(101, "onOffLight")])
    harness.start()
    return harness


def report(h, *warnings):
    h.bridge._report_node_warnings(status(None, warnings=list(warnings)))


def said(mock_logger, text) -> int:
    """How many logger.warning CALLS carried this text (not substring luck across calls)."""
    return sum(1 for call in mock_logger.warning.call_args_list
               if text in (str(call.args[0]) % call.args[1:] if len(call.args) > 1 else str(call.args[0])))


class TestStandingWarningIsSaidOnce:
    def test_notice_survives_a_churn_warning_arriving_clearing_and_returning(self, h, mock_logger):
        report(h, NOTICE)
        report(h, NOTICE, CHURN)
        report(h, NOTICE)
        report(h, NOTICE, CHURN)
        assert said(mock_logger, NOTICE) == 1
        assert said(mock_logger, CHURN) == 2

    def test_a_standing_persistence_warning_is_said_exactly_once_and_not_lost(self, h, mock_logger):
        for _ in range(6):
            report(h, PERSIST)
        assert said(mock_logger, PERSIST) == 1

    def test_a_new_warning_beside_a_standing_one_is_said_immediately_without_repeating_it(
            self, h, mock_logger):
        report(h, NOTICE)
        mock_logger.warning.reset_mock()
        report(h, NOTICE, CHURN)
        assert said(mock_logger, CHURN) == 1
        assert said(mock_logger, NOTICE) == 0


class TestClearingAndReturning:
    def test_a_warning_that_clears_completely_and_returns_is_said_again(
            self, h, mock_logger, bridge_mod):
        report(h, PERSIST)
        report(h)
        assert h.bridge._node_warnings == frozenset()
        report(h, PERSIST)
        assert said(mock_logger, PERSIST) == 2

    def test_one_warning_leaving_while_another_stays_logs_nothing(self, h, mock_logger):
        report(h, NOTICE, CHURN)
        mock_logger.warning.reset_mock()
        report(h, NOTICE)
        assert mock_logger.warning.call_count == 0
        assert h.bridge._node_warnings == frozenset({NOTICE})

    def test_a_warning_that_left_beside_a_standing_one_is_news_when_it_returns(self, h, mock_logger):
        report(h, NOTICE, CHURN)
        report(h, NOTICE)
        report(h, NOTICE, CHURN)
        assert said(mock_logger, CHURN) == 2 and said(mock_logger, NOTICE) == 1


class TestWithTheFailedEndpointFilter:
    @staticmethod
    def _both(h, st):
        h.bridge._apply_export_failures(st)
        h.bridge._report_node_warnings(st)

    def test_a_prefixed_warning_hidden_then_unhidden_does_not_re_log_a_standing_other(
            self, h, mock_logger):
        # Hidden: list sent and fully handled. Unhidden: an older node (list absent) sends the
        # prefixed text, so it passes the filter and joins the set beside the standing one.
        self._both(h, status([failure()], warnings=[PREFIXED, PERSIST]))
        self._both(h, status(None, warnings=[PREFIXED, PERSIST]))
        self._both(h, status([failure()], warnings=[PREFIXED, PERSIST]))
        assert said(mock_logger, PERSIST) == 1
        assert said(mock_logger, PREFIXED) == 1


class TestSessionBoundaries:
    """Export switched OFF ends the session for the latch; a reconnect does not."""

    @staticmethod
    def _attached(h, *warnings):
        h.bridge._on_attached(status(None, warnings=list(warnings)), False)

    def test_export_switched_off_and_on_says_a_still_present_warning_again(
            self, h, mock_logger, bridge_mod):
        self._attached(h, PERSIST, CHURN)
        h.prefs[bridge_mod.PREF_EXPORT_ENABLED] = False
        h.bridge.exports_changed()
        assert h.bridge._node_warnings == frozenset()
        h.prefs[bridge_mod.PREF_EXPORT_ENABLED] = True
        h.bridge.exports_changed()
        self._attached(h, PERSIST)
        assert said(mock_logger, PERSIST) == 2

    def test_a_plain_reattach_keeps_the_latch(self, h, mock_logger):
        self._attached(h, PERSIST)
        self._attached(h, PERSIST, CHURN)
        assert said(mock_logger, PERSIST) == 1 and said(mock_logger, CHURN) == 1

    def test_through_the_real_callers_attach_then_health_tick(self, h, mock_logger):
        self._attached(h, NOTICE)
        h.client.attached = True
        for warnings in ([NOTICE, CHURN], [NOTICE]):
            h.client.status = status(None, warnings=warnings)
            h.bridge.health_tick()
        assert said(mock_logger, NOTICE) == 1 and said(mock_logger, CHURN) == 1


def test_a_one_for_one_swap_logs_only_the_newcomer(h, mock_logger):
    report(h, NOTICE)
    mock_logger.warning.reset_mock()
    report(h, CHURN)
    assert said(mock_logger, CHURN) == 1 and said(mock_logger, NOTICE) == 0
