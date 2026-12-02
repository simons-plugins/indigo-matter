"""Issue #379 part 2 — the plugin ACTS on the bridge node's ``failedEndpoints``.

Part 1 made an attach succeed past a device the node could not build and report it. These
tests pin what the plugin does with the report, phrased as "when could this say nothing and be
wrong?": an old node that never sends the list must not read as "nothing failed", a standing
failure must not shout every poll, a failed un-export must not clear its debt, a retry must not
hammer the node, and the diagnostic itself must not be able to sink an attach.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

import bridge_protocol
from export_store import ExportEntry

from conftest import load_bridge_frames
from fakes import DimmerDevice, RelayDevice
from test_ct_learner import Clock
from test_export_bridge import (  # noqa: F401  (fixtures + helpers shared with the main suite)
    Harness, bridge_mod, devices, errors_of, infos_of, warnings_of)

FRAMES = load_bridge_frames()


def failure(device_id=102, *, stage="create", live=False, published_as=None, label="Hall Dimmer",
            reason="aggregator.add failed"):
    return {"indigoDeviceId": device_id, "label": label, "role": "dimmableLight",
            "publishedAs": published_as or f"indigo-{device_id}", "stage": stage, "live": live,
            "code": "internal", "reason": reason}


def status(failed=None, *, endpoints=(), warnings=(), unreadable=None):
    """A real parsed StatusReport. ``failed=None`` models an older node (key absent)."""
    payload = {"commissioned": True, "fabrics": [], "endpointCount": len(endpoints),
               "endpoints": [{"indigoDeviceId": d, "endpointNumber": 2 + i,
                              "publishedAs": f"indigo-{d}", "role": "dimmableLight"}
                             for i, d in enumerate(endpoints)],
               "drift": [], "driftChecked": True, "warnings": list(warnings),
               "subscriptionChurn": {"checked": True, "active": False, "peers": []}}
    if failed is not None:
        payload["failedEndpoints"] = list(failed) + ([unreadable] if unreadable is not None else [])
    return bridge_protocol.parse_status(payload)


def count_said(logger, fragment: str) -> int:
    return sum(1 for text in (warnings_of(logger),) for _ in range(text.count(fragment)))


@pytest.fixture
def h(bridge_mod, mock_logger, devices):
    harness = Harness(bridge_mod, mock_logger, devices,
                      [ExportEntry(102, "dimmableLight"), ExportEntry(101, "onOffLight")])
    harness.start()
    return harness


class TestLatch:
    def test_a_standing_failure_is_said_once_not_every_poll(self, h, mock_logger):
        for _ in range(5):
            h.bridge._apply_export_failures(status([failure()]))
        assert warnings_of(mock_logger).count("export problem") == 1

    def test_the_warning_names_the_device_the_stage_the_fate_and_the_reason(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(reason="endpoint id already in use")]))
        said = warnings_of(mock_logger)
        assert '"Hall Dimmer" (Indigo device 102)' in said          # the Indigo name, from the device
        assert "could not be added" in said
        assert "not in your ecosystems" in said                     # live: false
        assert "endpoint id already in use" in said

    def test_a_changed_live_flag_is_said_again(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="update", live=True)]))
        h.bridge._apply_export_failures(status([failure(stage="update", live=False)]))
        assert warnings_of(mock_logger).count("export problem") == 2
        assert "still in your ecosystems" in warnings_of(mock_logger)

    def test_a_changed_stage_is_said_again(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="create")]))
        h.bridge._apply_export_failures(status([failure(stage="state", live=True)]))
        assert warnings_of(mock_logger).count("export problem") == 2

    def test_an_unknown_stage_still_warns_with_generic_wording(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="teleport")]))
        said = warnings_of(mock_logger)
        assert "export problem" in said and "teleport" in said and "does not know" in said

    def test_recovery_is_announced_only_when_the_device_has_an_endpoint_again(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure()]))
        h.bridge._apply_export_failures(status([], endpoints=[102]))
        assert "is exported again" in infos_of(mock_logger)

    def test_an_unexported_device_drops_its_latch_silently(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure()]))
        h.bridge._apply_export_failures(status([], endpoints=[]))      # gone, not fixed
        assert "exported again" not in infos_of(mock_logger)
        # ...and the latch really was dropped: the same failure later is news again.
        h.bridge._apply_export_failures(status([failure()]))
        assert warnings_of(mock_logger).count("export problem") == 2

    def test_unreadable_entries_are_said_once_per_count(self, h, mock_logger):
        for _ in range(3):
            h.bridge._apply_export_failures(status([], unreadable={"nonsense": True}))
        said = warnings_of(mock_logger)
        assert said.count("could not read") == 1 and "1 export failure report" in said

    def test_a_non_list_failure_value_counts_as_unreadable_not_as_none_failed(self, h, mock_logger):
        raw = bridge_protocol.parse_status({"commissioned": True, "failedEndpoints": "boom"})
        h.bridge._apply_export_failures(raw)
        assert "could not read" in warnings_of(mock_logger)

    def test_the_failure_latch_survives_a_reattach(self, h, mock_logger):
        """Chosen on purpose (see `_on_attached`): a bouncing socket must not repeat a standing failure."""
        h.bridge._on_attached(status([failure()]))
        h.bridge._on_attached(status([failure()]))
        assert warnings_of(mock_logger).count("export problem") == 1


class TestOlderNode:
    def test_a_node_that_never_sent_the_list_triggers_no_failure_handling(self, h, mock_logger):
        h.bridge._apply_export_failures(status(None))
        assert "export problem" not in warnings_of(mock_logger)
        assert h.bridge.failures_for(device_id=102) == []

    def test_its_prefixed_warnings_are_still_logged(self, h, mock_logger):
        text = f"{bridge_protocol.FAILED_ENDPOINT_WARNING_PREFIX} 7 (Lamp) at stage create: boom"
        h.bridge._report_node_warnings(status(None, warnings=[text]))
        assert text in warnings_of(mock_logger)

    def test_the_health_count_is_unknown_not_zero(self, h, mock_logger):
        h.bridge._on_attached(status(None))
        states = h.health_devices[0].states
        assert states["exportFailures"] == -1, "an old node must never read as 0 failures"
        writes = [kv for w in h.health_devices[0].writes for kv in w if kv["key"] == "exportFailures"]
        assert writes[-1]["uiValue"] == "unknown"

    def test_a_node_that_reports_none_is_a_real_zero(self, h):
        h.bridge._on_attached(status([]))
        assert h.health_devices[0].states["exportFailures"] == 0
        assert h.health_devices[0].states["exportFailuresDetail"] == ""


class TestPrefixedWarningsAreHiddenOnlyWhenSent:
    PREFIXED = f"{bridge_protocol.FAILED_ENDPOINT_WARNING_PREFIX} 102 (Hall Dimmer) at stage create: boom"

    def test_hidden_when_the_list_was_sent_but_other_warnings_still_say(self, h, mock_logger):
        h.bridge._report_node_warnings(
            status([failure()], warnings=[self.PREFIXED, "could not write the endpoint map"]))
        said = warnings_of(mock_logger)
        assert "could not write the endpoint map" in said
        assert self.PREFIXED not in said

    def test_a_failure_clearing_does_not_re_announce_a_standing_other_warning(self, h, mock_logger):
        other = "could not write the endpoint map"
        h.bridge._report_node_warnings(status([failure()], warnings=[self.PREFIXED, other]))
        h.bridge._report_node_warnings(status([], warnings=[other]))
        assert warnings_of(mock_logger).count(other) == 1

    def test_only_prefixed_warnings_means_nothing_is_said_and_the_latch_empties(self, h, mock_logger):
        h.bridge._report_node_warnings(status([failure()], warnings=[self.PREFIXED]))
        assert warnings_of(mock_logger) == ""
        assert h.bridge._node_warnings == frozenset()


class TestGoldenFrames:
    def test_attach_with_a_failed_endpoint_end_to_end(self, h, mock_logger):
        frame = FRAMES["attach_with_failed_endpoint"]["response"]["result"]
        parsed = bridge_protocol.parse_status(copy.deepcopy(frame))
        h.bridge._on_attached(parsed)
        said = warnings_of(mock_logger)
        assert "Porch Light" in said and "123456791" in said
        assert "endpoint id already in use" in said
        assert "export failed for device" not in said, "the node's own prefixed warning is not repeated"
        assert [f.published_as for f in h.bridge.failures_for(device_id=123456791)] == ["indigo-123456791"]

    def test_get_status_with_every_stage_warns_once_per_identity(self, h, mock_logger):
        frame = FRAMES["get_status_failed_endpoints"]["response"]["result"]
        parsed = bridge_protocol.parse_status(copy.deepcopy(frame))
        h.bridge._apply_export_failures(parsed)
        h.bridge._apply_export_failures(parsed)
        assert warnings_of(mock_logger).count("export problem") == len(parsed.failed_endpoints)
        assert h.health_devices[0].states["exportFailures"] == len(parsed.failed_endpoints)


class TestNeverRaises:
    @pytest.mark.parametrize("junk", [
        None, object(), SimpleNamespace(),
        SimpleNamespace(failed_endpoints_sent=True),
        SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=[object(), 5, None],
                        endpoints=None, failed_endpoints_unreadable="x"),
        SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=7, endpoints=7),
    ])
    def test_garbage_status_is_absorbed(self, h, junk):
        h.bridge._apply_export_failures(junk)        # must not raise

    def test_a_failing_health_device_does_not_stop_the_warning(self, h, mock_logger):
        h.health_device_fail = True
        h.bridge._on_attached(status([failure()]))
        assert "export problem" in warnings_of(mock_logger)


class TestStatePushAndRetry:
    def _failed_no_endpoint(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        h.client.fail["set_state"] = AssertionError("set_state must not be sent for this device")
        return h.bridge._now

    def _change(self, h, level):
        h.bridge.device_updated(DimmerDevice(102, "Hall Dimmer", onState=True, brightness=40),
                                DimmerDevice(102, "Hall Dimmer", onState=True, brightness=level))

    def test_set_state_is_skipped_and_an_upsert_is_sent_instead(self, h):
        self._failed_no_endpoint(h)
        self._change(h, 90)
        assert "set_state" not in h.client.names()
        assert h.client.names().count("upsert_endpoint") == 1

    def test_at_most_one_retry_per_minute_per_device(self, h):
        clock = self._failed_no_endpoint(h)
        self._change(h, 90)
        clock.advance(59)
        self._change(h, 91)
        assert h.client.names().count("upsert_endpoint") == 1
        clock.advance(2)
        self._change(h, 92)
        assert h.client.names().count("upsert_endpoint") == 2
        assert "set_state" not in h.client.names()

    def test_one_in_flight_per_device(self, h):
        clock = self._failed_no_endpoint(h)
        h.bridge._retry_inflight.add(102)
        clock.advance(500)
        self._change(h, 90)
        assert "upsert_endpoint" not in h.client.names()

    def test_a_device_with_other_devices_failing_still_gets_set_state(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure(101, label="Study Plug")], endpoints=[102])
        h.bridge._apply_export_failures(h.client.status)
        self._change(h, 90)
        assert h.client.only("set_state") == ("set_state", 102, {"level": 90})

    def test_a_failure_that_is_still_live_with_an_endpoint_keeps_receiving_set_state(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure(stage="state", live=True)], endpoints=[102])
        h.bridge._apply_export_failures(h.client.status)
        self._change(h, 90)
        assert h.client.only("set_state") == ("set_state", 102, {"level": 90})
        assert "upsert_endpoint" not in h.client.names()

    def test_a_successful_retry_clears_the_latch_through_the_status_read_back(self, h, mock_logger):
        self._failed_no_endpoint(h)
        h.client.status = status([], endpoints=[101, 102])       # what the node says after the upsert
        self._change(h, 90)
        assert "is exported again" in infos_of(mock_logger)
        assert h.bridge.failures_for(device_id=102) == []

    def test_a_failed_retry_is_quiet_and_does_not_clear_the_failure(self, h, mock_logger):
        self._failed_no_endpoint(h)
        h.client.fail["upsert_endpoint"] = RuntimeError("still cannot build")
        before = warnings_of(mock_logger)
        self._change(h, 90)
        assert warnings_of(mock_logger) == before
        assert h.bridge.failures_for(device_id=102)


class TestReplaceAllDebt:
    def _debt(self, bridge_mod, mock_logger, devices):
        harness = Harness(bridge_mod, mock_logger, devices, [])
        harness.start()
        harness.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 2
        return harness

    def test_a_remove_failure_keeps_the_debt_and_the_client(self, bridge_mod, mock_logger, devices):
        h = self._debt(bridge_mod, mock_logger, devices)
        h.bridge._on_attached(status([failure(stage="remove", live=True)], endpoints=[102]),
                              carried_replace_all=True)
        assert h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 2
        assert "NOT finished" in warnings_of(mock_logger) and "1 accessory" in warnings_of(mock_logger)
        assert h.client.closed is False and "close" not in h.client.names()

    def test_without_a_remove_failure_the_debt_is_discharged(self, bridge_mod, mock_logger, devices):
        h = self._debt(bridge_mod, mock_logger, devices)
        h.bridge._on_attached(status([failure(stage="create")]), carried_replace_all=True)
        assert bridge_mod.PREF_PENDING_REPLACE_ALL not in h.prefs

    def test_an_older_node_discharges_as_before(self, bridge_mod, mock_logger, devices):
        h = self._debt(bridge_mod, mock_logger, devices)
        h.bridge._on_attached(status(None), carried_replace_all=True)
        assert bridge_mod.PREF_PENDING_REPLACE_ALL not in h.prefs

    def test_the_mid_session_un_export_also_keeps_the_debt(self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        client = h.start()
        client.status = status([failure(101, stage="remove", live=True)])
        h.store.remove(101)
        h.bridge.exports_changed()
        assert h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 1
        assert "NOT finished" in warnings_of(mock_logger)

    def test_the_mid_session_un_export_clears_the_debt_when_nothing_failed(
            self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        client = h.start()
        client.status = status([])
        h.store.remove(101)
        h.bridge.exports_changed()
        assert bridge_mod.PREF_PENDING_REPLACE_ALL not in h.prefs


class TestMigrateAndReplace:
    def test_failures_for_finds_the_new_identity_and_the_device(self, h):
        h.bridge._apply_export_failures(status([failure(102, stage="rekey", live=True,
                                                         published_as="indigo-101")]))
        assert h.bridge.failures_for(published_as="indigo-101")
        assert h.bridge.failures_for(device_id=102)
        assert not h.bridge.failures_for(device_id=999, published_as="indigo-5")


class TestHealthStates:
    def test_count_and_names_are_written(self, h):
        h.bridge._on_attached(status([failure(102, label="Hall Dimmer"),
                                      failure(101, label="Study Plug", stage="update", live=True)]))
        states = h.health_devices[0].states
        assert states["exportFailures"] == 2
        assert states["exportFailuresDetail"] == "Hall Dimmer, Study Plug"

    def test_unreadable_entries_count_so_the_number_is_never_flattering(self, h):
        h.bridge._on_attached(status([failure()], unreadable={"nonsense": 1}))
        assert h.health_devices[0].states["exportFailures"] == 2

    def test_the_detail_is_bounded(self, h, bridge_mod):
        import bridge_health
        failed = [failure(1000 + n, label=f"Accessory number {n:03d} with a long name")
                  for n in range(40)]
        h.bridge._on_attached(status(failed))
        detail = h.health_devices[0].states["exportFailuresDetail"]
        assert len(detail) < bridge_health.EXPORT_FAILURES_DETAIL_MAX + 40
        assert detail.endswith("more") and "… and" in detail
        assert h.health_devices[0].states["exportFailures"] == 40

    def test_writes_happen_only_on_a_change(self, h):
        h.bridge._on_attached(status([failure()]))
        count = lambda: sum(1 for w in h.health_devices[0].writes          # noqa: E731
                            if any(kv["key"] == "exportFailures" for kv in w))
        first = count()
        for _ in range(4):
            h.bridge._apply_export_failures(status([failure()]))
        assert count() == first
        h.bridge._apply_export_failures(status([]))
        assert count() == first + 1

    def test_marking_health_unknown_makes_the_count_unknown(self, h):
        h.bridge._on_attached(status([]))
        assert h.health_devices[0].states["exportFailures"] == 0
        h.bridge._health._mark_health_unknown()
        assert h.health_devices[0].states["exportFailures"] == -1

    def test_unknown_never_creates_the_device(self, h):
        h.bridge._health._mark_health_unknown()
        assert h.health_devices == []


class TestRefusedAttachTexts:
    def _with_node(self, h, version):
        h.client.hello = SimpleNamespace(bridge_version=version)

    def test_an_older_node_is_named_in_the_part_way_text(self, h, mock_logger):
        self._with_node(h, "0.18.0")
        h.bridge._on_attach_refused(
            bridge_protocol.ERR_INTERNAL,
            f"device 7: {bridge_protocol.STATE_NOT_APPLIED_PHRASE} and it may show stale state")
        said = errors_of(mock_logger)
        assert "older release" in said and "0.18.0" in said and "Install/update the Matter bridge" in said

    def test_a_current_node_is_not_called_older(self, h, mock_logger):
        self._with_node(h, "0.19.0")
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "node is confused")
        assert "older release" not in errors_of(mock_logger)

    def test_an_unknown_version_is_not_guessed_at(self, h, mock_logger):
        h.client.hello = None
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "node is confused")
        assert "older release" not in errors_of(mock_logger)

    def test_the_generic_refusal_no_longer_claims_nothing_is_exported(self, h, mock_logger):
        self._with_node(h, "0.19.0")
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "node is confused")
        said = errors_of(mock_logger)
        assert "Nothing is being exported" not in said and "partly applied" in said

    def test_a_stale_node_is_named_even_though_it_never_attaches(self, h, mock_logger):
        self._with_node(h, "0.17.0")
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "boom")
        assert "upgrading the plugin does not upgrade the bridge node" in warnings_of(mock_logger)

    def test_a_refusal_before_any_hello_is_safe(self, h):
        h.client.hello = None
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "boom")     # must not raise


class TestExportDialogMarker:
    def test_a_failed_device_row_is_marked_and_others_are_not(self, h):
        h.bridge._apply_export_failures(status([failure(102)]))
        assert h.bridge.export_failed_device_ids() == frozenset({102})

    def test_nothing_is_marked_for_an_older_node(self, h):
        h.bridge._apply_export_failures(status([failure(102)]))
        h.bridge._apply_export_failures(status(None))
        assert h.bridge.export_failed_device_ids() == frozenset()
