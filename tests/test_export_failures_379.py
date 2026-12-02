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

    @staticmethod
    def _both(h, st):
        """Callers run the failure handler first, then the node-warning report (A3)."""
        h.bridge._apply_export_failures(st)
        h.bridge._report_node_warnings(st)

    def test_hidden_when_the_list_was_sent_but_other_warnings_still_say(self, h, mock_logger):
        self._both(h, status([failure()], warnings=[self.PREFIXED, "could not write the endpoint map"]))
        said = warnings_of(mock_logger)
        assert "could not write the endpoint map" in said
        assert self.PREFIXED not in said

    def test_a_failure_clearing_does_not_re_announce_a_standing_other_warning(self, h, mock_logger):
        other = "could not write the endpoint map"
        self._both(h, status([failure()], warnings=[self.PREFIXED, other]))
        self._both(h, status([], warnings=[other]))
        assert warnings_of(mock_logger).count(other) == 1

    def test_only_prefixed_warnings_means_the_node_text_is_not_repeated_and_the_latch_empties(
            self, h, mock_logger):
        self._both(h, status([failure()], warnings=[self.PREFIXED]))
        assert "the bridge node reports" not in warnings_of(mock_logger)
        assert h.bridge._node_warnings == frozenset()

    def test_kept_when_some_entries_could_not_be_read(self, h, mock_logger):
        """The node's own text is then the only thing naming the unreadable failure."""
        self._both(h, status([failure()], warnings=[self.PREFIXED], unreadable={"nonsense": 1}))
        assert self.PREFIXED in warnings_of(mock_logger)

    def test_kept_when_the_failure_handler_itself_crashed(self, h, mock_logger, monkeypatch):
        monkeypatch.setattr(h.bridge, "_failure_text", lambda entry: 1 / 0)
        self._both(h, status([failure()], warnings=[self.PREFIXED]))
        said = warnings_of(mock_logger)
        assert self.PREFIXED in said, "a handler crash must not hide the only report of the failure"
        assert "could not process the bridge node's export failure report" in said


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
    @pytest.mark.parametrize("junk,expected", [
        (None, 0),                                              # nothing observed: untouched
        (object(), -1),                                         # key not sent: older node
        (SimpleNamespace(), -1),
        (SimpleNamespace(failed_endpoints_sent=True), 0),       # sent, empty: a real zero
        (SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=[object(), None],
                         endpoints=[], failed_endpoints_unreadable=0), 2),   # counted, not dropped
        (SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=[object(), 5, None],
                         endpoints=None, failed_endpoints_unreadable=1), 4),
    ])
    def test_garbage_is_absorbed_and_the_outcome_is_pinned(self, h, junk, expected):
        """Garbage entries are unreadable reports, counted in the number (never dropped to
        flatter it); a missing key is unknown; nothing raises."""
        h.bridge._on_attached(status([]))
        h.bridge._apply_export_failures(junk)
        assert h.health_devices[0].states["exportFailures"] == expected
        assert h.health_devices[0].discarded == []

    @pytest.mark.parametrize("junk", [
        SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=7, endpoints=7),
        SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=[], endpoints=7),
    ])
    def test_garbage_that_breaks_the_handler_is_said_and_reads_as_unknown(self, h, mock_logger, junk):
        """A swallowed exception must not be silent (A3): one warning per streak, health unknown,
        snapshot not current."""
        h.bridge._on_attached(status([failure()]))
        assert h.health_devices[0].states["exportFailures"] == 1
        assert h.bridge._apply_export_failures(junk) is False
        assert h.bridge._apply_export_failures(junk) is False
        assert warnings_of(mock_logger).count("could not process the bridge node's export failure report") == 1
        assert h.health_devices[0].states["exportFailures"] == -1
        assert h.bridge.failure_report_state() == "incomplete"
        assert h.bridge.export_failed_device_ids() == frozenset()

    @pytest.mark.parametrize("how", ["write_fails", "health_method_raises"])
    def test_a_failing_health_device_cannot_sink_the_debt_rule_or_the_warning(
            self, bridge_mod, mock_logger, devices, monkeypatch, how):
        """The attach path must survive the health device failing INSIDE the failure handler:
        the un-export debt is still kept (the verdict comes from the status, not the device) and
        the failure is still said."""
        from fakes import FakeHealthDevice
        harness = Harness(bridge_mod, mock_logger, devices, [])
        harness.start()
        dev = FakeHealthDevice(9000)
        harness.health_devices.append(dev)
        devices.add(dev)
        if how == "write_fails":
            dev.fail_writes = True
        else:
            monkeypatch.setattr(harness.bridge._health, "_apply_export_failures",
                                lambda *a, **k: 1 / 0)
        harness.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 2
        harness.bridge._on_attached(status([failure(101, stage="remove", live=True)]),
                                    carried_replace_all=True)
        assert harness.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 2
        assert "export problem" in warnings_of(mock_logger)
        assert "NOT finished" in warnings_of(mock_logger)

    def test_the_handler_warning_re_arms_after_a_good_report(self, h, mock_logger):
        junk = SimpleNamespace(failed_endpoints_sent=True, failed_endpoints=[], endpoints=7)
        h.bridge._apply_export_failures(junk)
        h.bridge._apply_export_failures(status([]))
        h.bridge._apply_export_failures(junk)
        assert warnings_of(mock_logger).count("could not process the bridge node's export failure report") == 2


class TestStatePushAndRetry:
    def _failed_no_endpoint(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        h.client.fail["set_state"] = AssertionError("set_state must not be sent for this device")
        return h.bridge._now

    def _change(self, h, level):
        h.devices[102].brightness = level            # what a spec built NOW reads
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

    def test_a_failed_retry_does_not_clear_the_failure(self, h):
        self._failed_no_endpoint(h)
        h.client.fail["upsert_endpoint"] = RuntimeError("still cannot build")
        self._change(h, 90)
        assert h.bridge.failures_for(device_id=102)

    def test_a_node_recorded_internal_failure_is_debug_only(self, h, mock_logger):
        self._failed_no_endpoint(h)
        h.client.fail["upsert_endpoint"] = bridge_protocol.BridgeProtocolError(
            bridge_protocol.ERR_INTERNAL, "aggregator.add failed")
        before = warnings_of(mock_logger)
        self._change(h, 90)
        assert warnings_of(mock_logger) == before

    def test_any_other_retry_failure_is_a_warning_once_per_device_and_code(self, h, mock_logger):
        clock = self._failed_no_endpoint(h)
        h.client.fail["upsert_endpoint"] = ConnectionError("socket died")
        self._change(h, 90)
        clock.advance(61)
        self._change(h, 91)
        said = warnings_of(mock_logger)
        assert said.count("retrying the export of device 102 failed") == 1
        assert "ConnectionError" in said
        clock.advance(61)
        h.client.fail["upsert_endpoint"] = bridge_protocol.BridgeProtocolError(
            bridge_protocol.ERR_ROLE_CHANGE, "refused")
        self._change(h, 92)
        assert warnings_of(mock_logger).count("retrying the export of device 102 failed") == 2

    def test_a_rekey_entry_under_a_device_with_no_endpoint_is_not_retried(self, h):
        """The node refuses a plain upsert for it (role_change) and records nothing."""
        h.bridge._now = Clock()
        h.client.status = status([failure(stage="rekey", live=True)], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        self._change(h, 90)
        assert "upsert_endpoint" not in h.client.names()

    def test_a_recreate_entry_is_retried(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure(stage="recreate")], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        self._change(h, 90)
        assert h.client.names().count("upsert_endpoint") == 1

    def test_a_resave_that_succeeds_ends_the_gate_at_once(self, h):
        """A5: after `upsert()` lands the device HAS an endpoint, so the next change is a plain
        set_state, not swallowed until the next poll."""
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        h.bridge.upsert(102)
        assert h.bridge.failures_for(device_id=102) == []
        self._change(h, 90)
        assert h.client.only("set_state") == ("set_state", 102, {"level": 90})

    def test_a_successful_remove_drops_the_devices_entries(self, h):
        h.bridge._apply_export_failures(status([failure()], endpoints=[]))
        h.bridge.remove(102)
        assert h.bridge.failures_for(device_id=102) == []

    def test_a_change_during_an_in_flight_retry_still_reaches_the_node(self, h):
        """A5: the retry's spec was built before the change; a second, fresh upsert follows."""
        self._failed_no_endpoint(h)
        orig = h.client.upsert_endpoint
        seen = []

        async def during(spec, timeout=None):
            if not seen:
                seen.append(1)
                self._change(h, 91)          # lands while the first retry is in flight
            return await orig(spec)

        h.client.upsert_endpoint = during
        self._change(h, 90)
        upserts = [c for c in h.client.calls if c[0] == "upsert_endpoint"]
        assert len(upserts) == 2
        assert upserts[-1][1].states.get("level") == 91, "the final state is what the node gets last"

    def test_a_change_while_rate_limited_is_carried_by_the_next_retrys_fresh_spec(self, h):
        clock = self._failed_no_endpoint(h)
        h.client.fail["upsert_endpoint"] = ConnectionError("down")
        self._change(h, 90)
        clock.advance(10)
        self._change(h, 95)                                  # rate limited, swallowed
        clock.advance(60)
        h.client.fail.pop("upsert_endpoint")
        self._change(h, 96)
        last = [c for c in h.client.calls if c[0] == "upsert_endpoint"][-1]
        assert last[1].states.get("level") == 96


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

    PART_WAY = (bridge_protocol.ERR_INTERNAL,
                f"device 7: {bridge_protocol.STATE_NOT_APPLIED_PHRASE} and it may show stale state")

    def test_an_older_node_is_named_without_a_useless_menu_pointer_while_the_pin_is_older(
            self, h, mock_logger, monkeypatch):
        """While the pin is older than 0.19.0 the install menu would reinstall the same version."""
        import bridge_agent
        monkeypatch.setattr(bridge_agent, "DEFAULT_INSTALL_SPEC", "indigo-matter-bridge@0.18.0")
        self._with_node(h, "0.18.0")
        h.bridge._on_attach_refused(*self.PART_WAY)
        said = errors_of(mock_logger)
        assert "0.18.0" in said and "stop at the first device they cannot build" in said
        assert "not available yet" in said
        assert "Install/update the Matter bridge" not in said

    def test_the_menu_is_offered_once_the_pin_reaches_the_fix(self, h, mock_logger):
        """Runs against the real pin: it must be 0.19.0 or later, or this release ships no fix."""
        self._with_node(h, "0.18.0")
        h.bridge._on_attach_refused(*self.PART_WAY)
        said = errors_of(mock_logger)
        assert "Install/update the Matter bridge" in said and "not available yet" not in said

    def test_a_prerelease_of_the_fixed_version_is_not_called_older(self, h, mock_logger):
        self._with_node(h, "0.19.0-rc.1")
        h.bridge._on_attach_refused(*self.PART_WAY)
        assert "stop at the first device" not in errors_of(mock_logger)

    @pytest.mark.parametrize("code", [bridge_protocol.ERR_MALFORMED_ARGS,
                                      bridge_protocol.ERR_VERSION_MISMATCH,
                                      "mass_removal_refused"])
    def test_a_pre_mutation_refusal_says_nothing_about_partial_application(
            self, h, mock_logger, code):
        self._with_node(h, "0.18.0")
        h.bridge._on_attach_refused(code, "duplicate publishedAs")
        said = errors_of(mock_logger)
        assert "partly applied" not in said and "stop at the first device" not in said
        assert "No state updates reach your ecosystems until this is fixed" in said

    def test_an_internal_refusal_keeps_the_true_half_of_the_old_message(self, h, mock_logger):
        self._with_node(h, "0.18.0")
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "boom")
        said = errors_of(mock_logger)
        assert "partly applied" in said
        assert "No state updates reach your ecosystems until this is fixed" in said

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
    def test_the_failed_device_ids_are_exposed_for_the_row_marker(self, h):
        h.bridge._apply_export_failures(status([failure(102)]))
        assert h.bridge.export_failed_device_ids() == frozenset({102})

    def test_nothing_is_marked_for_an_older_node(self, h):
        h.bridge._apply_export_failures(status([failure(102)]))
        h.bridge._apply_export_failures(status(None))
        assert h.bridge.export_failed_device_ids() == frozenset()


class TestDebtUnconfirmable:
    """A1: "no remove entry" proves nothing when entries could not be read or are of an unknown kind."""

    def _debt(self, bridge_mod, mock_logger, devices):
        harness = Harness(bridge_mod, mock_logger, devices, [])
        harness.start()
        harness.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 2
        return harness

    @pytest.mark.parametrize("st", [
        # a remove entry whose `live` is not a bool: it is unreadable, so not a "remove" entry at all
        status([], unreadable={"indigoDeviceId": 102, "stage": "remove", "live": "no"}),
        status([failure(stage="teleport")]),
        bridge_protocol.parse_status({"commissioned": True, "failedEndpoints": "boom"}),
    ])
    def test_an_attach_that_cannot_confirm_the_removals_keeps_the_debt(
            self, bridge_mod, mock_logger, devices, st):
        h = self._debt(bridge_mod, mock_logger, devices)
        h.bridge._on_attached(st, carried_replace_all=True)
        assert h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 2
        assert "NOT finished" in warnings_of(mock_logger) and "could not confirm" in warnings_of(mock_logger)
        assert h.client.closed is False

    def test_the_mid_session_un_export_also_keeps_the_debt_when_it_cannot_confirm(
            self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        client = h.start()
        client.status = status([], unreadable={"nonsense": 1})
        h.store.remove(101)
        h.bridge.exports_changed()
        assert h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 1
        assert "could not confirm" in warnings_of(mock_logger)

    def test_the_mid_session_un_export_names_the_stuck_accessories_before_closing(
            self, bridge_mod, mock_logger, devices):
        """A7."""
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        client = h.start()
        client.status = status([failure(101, stage="remove", live=True, label="Study Plug")])
        h.store.remove(101)
        h.bridge.exports_changed()
        said = warnings_of(mock_logger)
        assert '"Study Plug" (Indigo device 101)' in said and "could not be removed" in said
        assert said.index("export problem") < said.index("NOT finished")


class TestStuckUnExportRetry:
    """A2/R1/R4: a stuck un-export is re-sent from the poll only while NOTHING is exported."""

    STUCK = None

    def _stuck(self, bridge_mod, mock_logger, devices, entries=()):
        h = Harness(bridge_mod, mock_logger, devices, list(entries))
        h.start()
        h.bridge._now = Clock()
        h.client.attached = True
        h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 2
        h.client.status = status([failure(101, stage="remove", live=True)])
        h.bridge._on_attached(h.client.status, carried_replace_all=True)
        assert h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] == 2
        return h

    def _tick(self, h, bridge_mod, n=1):
        for _ in range(n):
            h.bridge._now.advance(bridge_mod.UN_EXPORT_RETRY_INTERVAL + 1)
            h.bridge.health_tick()

    def test_the_poll_re_sends_an_empty_replace_all_attach_and_discharges(
            self, bridge_mod, mock_logger, devices):
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.client.status = status([], endpoints=[])               # the node can remove it now
        self._tick(h, bridge_mod)
        _name, endpoints, replace_all = h.client.only("attach")
        assert endpoints == [] and replace_all is True
        assert h.client.attach_timeouts[-1] >= bridge_mod.attach_timeout_for(2)
        assert bridge_mod.PREF_PENDING_REPLACE_ALL not in h.prefs
        assert "outstanding un-export completed" in infos_of(mock_logger)
        assert h.client.closed is True, "nothing exported: the client goes once the debt is paid"

    def test_many_stuck_retries_say_it_once_and_never_reset_the_reconnect_latches(
            self, bridge_mod, mock_logger, devices):
        """R1: a periodic retry is not a reconnect."""
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.bridge.expect_restart()                       # an Install/update restart window
        h.bridge._restart_expected_until = h.bridge._now() + 10 ** 6    # outlives the test's clock
        h.bridge._halted_reported = True
        h.bridge._refusal_reported = "internal"
        attached_before = infos_of(mock_logger).count("bridge node attached")
        self._tick(h, bridge_mod, 6)
        assert h.client.names().count("attach") == 6
        assert warnings_of(mock_logger).count("NOT finished") == 1
        assert infos_of(mock_logger).count("bridge node attached") == attached_before
        assert h.bridge._restart_expected() is True
        assert h.bridge._halted_reported is True
        assert h.bridge._refusal_reported == "internal"

    def test_the_warning_is_said_again_when_the_stuck_pair_changes_and_completion_re_arms_it(
            self, bridge_mod, mock_logger, devices):
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.client.status = status([failure(101, stage="remove", live=True),
                                  failure(102, stage="remove", live=True)])
        self._tick(h, bridge_mod)
        assert warnings_of(mock_logger).count("NOT finished") == 2
        h.client.status = status([])
        self._tick(h, bridge_mod)
        assert infos_of(mock_logger).count("outstanding un-export completed") == 1
        assert h.bridge._debt_stuck_said is None

    def test_a_failed_retry_warns_once_per_streak(self, bridge_mod, mock_logger, devices):
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.client.fail["attach"] = ConnectionError("down")
        self._tick(h, bridge_mod, 4)
        assert warnings_of(mock_logger).count("retry of the unfinished un-export failed") == 1

    def test_with_devices_exported_nothing_is_retried_and_the_text_says_so(
            self, bridge_mod, mock_logger, devices):
        """R4 (narrowed): a non-empty store would need a spec list built and sent while other
        traffic continues; that stays a reconnect/restart job, and the warning says exactly that."""
        h = self._stuck(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffLight")])
        self._tick(h, bridge_mod, 3)
        assert "attach" not in h.client.names()
        said = warnings_of(mock_logger)
        assert "next reconnect or when the plugin next starts" in said and "about every" not in said

    def test_the_empty_store_text_promises_the_retry(self, bridge_mod, mock_logger, devices):
        h = self._stuck(bridge_mod, mock_logger, devices)
        assert "about every 5 minutes" in warnings_of(mock_logger)
        assert h is not None

    def test_it_skips_while_a_reattach_or_the_mid_session_un_export_is_in_flight(
            self, bridge_mod, mock_logger, devices):
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.bridge._reattaching = True
        self._tick(h, bridge_mod)
        h.bridge._reattaching = False
        h.bridge._un_exporting = True
        self._tick(h, bridge_mod)
        assert "attach" not in h.client.names()

    def test_an_export_written_before_the_frame_goes_makes_the_retry_skip(
            self, bridge_mod, mock_logger, devices):
        import asyncio
        h = self._stuck(bridge_mod, mock_logger, devices)
        captured = []
        h.bridge._fire = lambda coro, what, lost="": captured.append(coro) or True
        h.bridge._now.advance(bridge_mod.UN_EXPORT_RETRY_INTERVAL + 1)
        h.bridge._retry_stuck_un_export(h.client)
        assert len(captured) == 1
        h.store.upsert(ExportEntry(101, "onOffLight"))          # D exported while it was queued
        asyncio.run(captured[0])
        assert "attach" not in h.client.names(), "an empty replace_all would have removed D"
        assert h.bridge._debt_retry_inflight is False

    def test_an_export_written_while_the_retry_is_in_flight_ends_up_on_the_node(
            self, bridge_mod, mock_logger, devices):
        """The retry's frame goes first; D's upsert frame follows it, and frames apply in order."""
        h = self._stuck(bridge_mod, mock_logger, devices)
        h.client.status = status([])
        orig = h.client.attach

        async def attach_then_export(endpoints=None, *, replace_all=False, timeout=None):
            result = await orig(endpoints, replace_all=replace_all, timeout=timeout)
            h.store.upsert(ExportEntry(101, "onOffLight"))
            h.bridge.upsert(101)
            return result

        h.client.attach = attach_then_export
        self._tick(h, bridge_mod)
        names = h.client.names()
        assert names.index("attach") < names.index("upsert_endpoint")
        assert h.client.closed is False, "an export exists now: the client must stay"


class TestSpecBuildsOffTheLoop:
    """R2/R3."""

    def _failed(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        return h.bridge._now

    def test_an_unbuildable_device_is_attempted_once_per_interval_not_every_poll(self, bridge_mod, h):
        clock = self._failed(h)
        builds = []

        def counting(entry, failed_lookups=None):
            builds.append(entry.indigo_device_id)
            return None

        h.bridge._spec_for = counting
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL + 1)
        for _ in range(10):
            h.bridge.health_tick()
        assert builds.count(102) == 1
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL + 1)
        for _ in range(10):
            h.bridge.health_tick()
        assert builds.count(102) == 2

    def test_the_poll_path_builds_its_spec_in_an_executor_not_on_the_loop(self, bridge_mod, h):
        import threading
        clock = self._failed(h)
        built_on, sent_on = [], []
        real = h.bridge._spec_for

        def spec(entry, failed_lookups=None):
            built_on.append(threading.get_ident())
            return real(entry, failed_lookups)

        h.bridge._spec_for = spec
        orig = h.client.upsert_endpoint

        async def upsert(spec_, timeout=None):
            sent_on.append(threading.get_ident())      # the loop's thread
            return await orig(spec_, timeout)

        h.client.upsert_endpoint = upsert
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL + 1)
        h.bridge.health_tick()
        assert built_on and sent_on
        assert built_on[0] != sent_on[0], "the blocking Indigo read must not run on the loop thread"

    def test_the_dirty_follow_up_is_built_off_the_loop_too(self, h):
        import threading
        clock = self._failed(h)
        clock.advance(0)
        built_on, sent_on = [], []
        real = h.bridge._spec_for

        def spec(entry, failed_lookups=None):
            built_on.append(threading.get_ident())
            return real(entry, failed_lookups)

        h.bridge._spec_for = spec
        orig = h.client.upsert_endpoint
        seen = []

        async def upsert(spec_, timeout=None):
            sent_on.append(threading.get_ident())
            if not seen:
                seen.append(1)
                h.devices[102].brightness = 91
                h.bridge.device_updated(_dim(0), _dim(91))      # in flight -> dirty
            return await orig(spec_, timeout)

        h.client.upsert_endpoint = upsert
        h.devices[102].brightness = 90
        h.bridge.device_updated(_dim(0), _dim(90))
        assert len(sent_on) == 2
        assert built_on[1] != sent_on[1], "the follow-up spec is not built on the loop"

    def test_device_names_are_resolved_without_the_failure_lock(self, h, monkeypatch):
        held = []

        def getter(device_id):
            held.append(h.bridge._failure_lock._is_owned())
            return None

        monkeypatch.setattr(h.bridge, "_device_getter", getter)
        h.bridge._apply_export_failures(status([failure()]))
        assert held and not any(held), "Indigo IPC must not happen under the lock"


class TestLookupFailureIsNotDeletion:
    """R4a: only "no such device" may queue a permanent removal."""

    def test_a_failed_lookup_is_not_a_deletion_and_marks_the_list_incomplete(self, h, mock_logger):
        def lookup(device_id):
            if device_id == 102:
                raise RuntimeError("IPC connection lost")
            return h.devices[device_id]

        h.bridge._device_lookup = lookup
        specs, incomplete = h.bridge.endpoint_specs_checked()
        assert [spec.indigo_device_id for spec in specs] == [101]
        assert h.bridge._confirmed_deleted == set()
        assert incomplete is True
        h.bridge.endpoint_specs()
        assert warnings_of(mock_logger).count("It is NOT deleted and its export is kept") == 1
        assert "withdrawn from your ecosystems until the next reconnect" in warnings_of(mock_logger)
        h.bridge._on_attached(status([], endpoints=[101]))
        assert h.store.get(102) is not None, "the allow-list entry must survive a hiccup"
        assert "remove_endpoint" not in h.client.names()

    def test_a_key_error_is_a_confirmed_deletion_as_before(self, h):
        def lookup(device_id):
            if device_id == 102:
                raise KeyError(device_id)
            return h.devices[device_id]

        h.bridge._device_lookup = lookup
        _specs, incomplete = h.bridge.endpoint_specs_checked()
        assert h.bridge._confirmed_deleted == {102}
        assert incomplete is False
        h.bridge._on_attached(status([], endpoints=[101]))
        assert h.store.get(102) is None
        assert ("remove_endpoint", 102) in h.client.calls

    def test_a_recovered_lookup_re_arms_the_latch_and_completes_the_list(self, h, mock_logger):
        failing = [True]

        def lookup(device_id):
            if device_id == 102 and failing[0]:
                raise RuntimeError("IPC connection lost")
            return h.devices[device_id]

        h.bridge._device_lookup = lookup
        h.bridge.endpoint_specs()
        failing[0] = False
        specs, incomplete = h.bridge.endpoint_specs_checked()
        assert sorted(spec.indigo_device_id for spec in specs) == [101, 102]
        assert incomplete is False
        failing[0] = True
        h.bridge.endpoint_specs()
        assert warnings_of(mock_logger).count("It is NOT deleted and its export is kept") == 2

    def test_the_real_strict_lookup_tells_absent_from_failed(self, bridge_mod):
        import sys

        class Absent:
            def __getitem__(self, key):
                raise KeyError(key)

        class Broken:
            def __getitem__(self, key):
                raise RuntimeError("IPC")

        indigo_mod = sys.modules["indigo"]
        original = getattr(indigo_mod, "devices", None)
        try:
            indigo_mod.devices = Absent()
            assert bridge_mod._indigo_device_strict(5) is None
            indigo_mod.devices = Broken()
            with pytest.raises(bridge_mod.DeviceLookupFailed):
                bridge_mod._indigo_device_strict(5)
        finally:
            indigo_mod.devices = original


class TestSnapshotLifetime:
    def test_marking_health_unknown_drops_the_snapshot_but_not_the_latch(self, h, mock_logger):
        h.bridge._on_attached(status([failure()]))
        assert h.bridge.export_failed_device_ids() == frozenset({102})
        h.bridge._health._mark_health_unknown()
        assert h.bridge.export_failed_device_ids() == frozenset()
        assert h.bridge.failure_report_state() == "unsent"
        h.bridge._on_attached(status([failure()]))          # the node comes back, same failure
        assert warnings_of(mock_logger).count("export problem") == 1

    def test_stop_drops_the_snapshot(self, h):
        h.bridge._on_attached(status([failure()]))
        h.bridge.stop()
        assert h.bridge.export_failed_device_ids() == frozenset()

    def test_an_older_node_also_clears_the_latches(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure()]))
        h.bridge._apply_export_failures(status(None))
        h.bridge._apply_export_failures(status([failure()]))
        assert warnings_of(mock_logger).count("export problem") == 2

    def test_the_lock_is_one_reentrant_lock_and_concurrent_applies_do_not_corrupt(self, h):
        import threading
        assert isinstance(h.bridge._failure_lock, type(threading.RLock()))
        errors = []

        def work(n):
            try:
                for i in range(200):
                    h.bridge._apply_export_failures(status([failure(100 + (i + n) % 5)]))
                    h.bridge.export_failed_device_ids()
                    h.bridge.failures_for(device_id=102)
            except Exception as exc:  # pylint: disable=broad-except
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []


class TestClearedMessages:
    def test_a_cleared_remove_entry_says_the_accessory_was_removed_even_with_an_endpoint(
            self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="remove", live=True)], endpoints=[102]))
        h.bridge._apply_export_failures(status([], endpoints=[102]))
        assert "has now been removed from your ecosystems" in infos_of(mock_logger)
        assert "exported again" not in infos_of(mock_logger)

    def test_a_cleared_remove_entry_says_it_when_there_is_no_endpoint_too(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="remove", live=True)]))
        h.bridge._apply_export_failures(status([]))
        assert "has now been removed from your ecosystems" in infos_of(mock_logger)


class TestHealthHardening:
    def test_a_recreated_health_device_gets_the_export_state_again(self, h, devices):
        h.bridge._on_attached(status([failure()]))
        old = h.health_devices[0]
        assert old.states["exportFailures"] == 1
        devices.drop(old.id)
        h.health_devices.clear()
        # a churn verdict that CHANGES makes the reporter resolve (and re-create) the device
        churning = {"checked": True, "active": True, "peers": [
            {"peerNodeId": "41869fbd537ef01", "fabricIndex": 1, "liveSessions": 5,
             "invalidDeletions": 3, "windowMinutes": 30, "since": "2026-08-23T09:12:00.000Z"}]}
        st = status([failure()])
        st.subscription_churn = bridge_protocol.parse_status(
            {"commissioned": True, "subscriptionChurn": churning}).subscription_churn
        h.bridge._on_attached(st)
        assert h.health_devices, "a replacement was created"
        assert h.health_devices[0].states["exportFailures"] == 1, "not left at Integer 0"

    def test_a_device_created_by_the_churn_verdict_is_written_in_the_same_tick(self, h):
        """An older node (no list) with a checked churn verdict: the device is created by the
        churn path AFTER the failure state was applied, and must not sit at 0 until the next tick."""
        h.client.attached = True
        h.client.status = status(None)
        h.bridge.health_tick()
        assert h.health_devices[0].states["exportFailures"] == -1

    def test_a_list_that_is_not_a_list_reads_as_unknown_not_one(self, h):
        h.bridge._on_attached(status([]))
        h.bridge._apply_export_failures(
            bridge_protocol.parse_status({"commissioned": True, "failedEndpoints": "boom"}))
        assert h.health_devices[0].states["exportFailures"] == -1
        assert h.bridge.failure_report_state() == "incomplete"

    def test_the_unreadable_phrase_is_not_counted_as_a_device_in_more(self, h):
        failed = [failure(1000 + n, label=f"Accessory number {n:03d} with a long name")
                  for n in range(40)]
        h.bridge._on_attached(status(failed, unreadable={"nonsense": 1}))
        detail = h.health_devices[0].states["exportFailuresDetail"]
        shown = len(detail.split(" … and ")[0].split(", "))
        more = int(detail.split(" … and ")[1].split(" more")[0])
        assert shown + more == 40
        assert detail.endswith("; 1 report(s) that could not be read")
        assert h.health_devices[0].states["exportFailures"] == 41

    def test_identity_less_entries_for_one_device_are_not_collapsed(self, h):
        a = dict(failure(102, stage="create"), publishedAs="")
        b = dict(failure(102, stage="create"), publishedAs="")
        c = dict(failure(102, stage="state", live=True), publishedAs="")
        h.bridge._on_attached(status([a, b, c]))
        assert h.health_devices[0].states["exportFailures"] == 3
        assert len(h.bridge.failures_for(device_id=102)) == 3

    def test_the_read_warning_latch_re_arms_after_a_good_read(self, h):
        h.health_device_finder_raises = RuntimeError("scan failed")
        h.bridge._apply_export_failures(status(None))
        assert h.bridge._health._health_read_warned is True
        h.health_device_finder_raises = None
        h.bridge._apply_export_failures(status(None))
        assert h.bridge._health._health_read_warned is False


# ---------------------------------------------------------------------------
# Review round 1 addendum (T1-T10)
# ---------------------------------------------------------------------------
from concurrent.futures import Future  # noqa: E402


class DeferredRuntime:
    """Queues coroutines instead of running them — models the real loop being busy."""
    is_running = True

    def __init__(self):
        self.submitted = []

    def submit(self, coro):
        self.submitted.append(coro)
        return Future()


def _fabric_status(failed, fabrics=()):
    payload = {"commissioned": True, "fabrics": list(fabrics), "endpointCount": 0, "endpoints": [],
               "drift": [], "driftChecked": True, "warnings": [],
               "subscriptionChurn": {"checked": True, "active": False, "peers": []}}
    if failed is not None:
        payload["failedEndpoints"] = list(failed)
    return bridge_protocol.parse_status(payload)


APPLE = [{"fabricIndex": 1, "label": "Apple Home", "vendorId": 4937}]


def _dim(level):
    return DimmerDevice(102, "Hall Dimmer", onState=True, brightness=level)


class TestPollAndHealthRegressions:
    def test_t1_the_poll_path_applies_failures(self, h, mock_logger):
        h.client.status = status([failure()])
        h.bridge.health_tick()
        assert "export problem" in warnings_of(mock_logger)
        assert h.health_devices[0].states["exportFailures"] == 1

    def test_t2_a_recreated_health_device_gets_the_standing_count(self, h):
        failed = [failure(102), failure(101, label="Study Plug")]
        h.bridge._on_attached(_fabric_status(failed))
        old = h.health_devices[0]
        assert old.states["exportFailures"] == 2
        h.devices.drop(old.id)
        h.health_devices.clear()
        st = _fabric_status(failed, APPLE)       # a fabric joins: the churn verdict changes
        h.bridge._health._apply_subscription_churn(st.subscription_churn, st.fabrics)
        h.bridge._apply_export_failures(st)
        assert h.health_devices[0] is not old
        assert h.health_devices[0].states["exportFailures"] == 2

    def test_t2_older_node_recreated_device_reads_unknown_over_three_ticks(self, h):
        h.bridge._on_attached(_fabric_status(None))
        old = h.health_devices[0]
        assert old.states["exportFailures"] == -1
        h.devices.drop(old.id)
        h.health_devices.clear()
        h.client.attached = True
        for _ in range(3):
            h.client.status = _fabric_status(None, APPLE)
            h.bridge.health_tick()
        assert h.health_devices[0].states["exportFailures"] == -1
        assert h.health_devices[0].discarded == []

    def test_t5_a_failed_health_write_is_retried_with_the_same_status(self, h):
        h.bridge._on_attached(status([]))
        dev = h.health_devices[0]
        dev.fail_writes = True
        h.bridge._apply_export_failures(status([failure()]))
        dev.fail_writes = False
        h.bridge._apply_export_failures(status([failure()]))
        assert dev.states["exportFailures"] == 1

    def test_t6_unknown_before_any_device_then_an_attach_creates_it(self, h):
        h.bridge._health._mark_health_unknown()
        assert h.health_devices == []
        h.bridge._on_attached(status(None))
        assert h.health_devices[0].states["exportFailures"] == -1


class TestRetryScheduling:
    def _failed(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        return h.bridge._now

    def _change(self, h, level):
        h.devices[102].brightness = level
        h.bridge.device_updated(_dim(0), _dim(level))

    def test_t3_a_dropped_change_gets_exactly_one_poll_driven_retry_with_the_current_state(self, h):
        clock = self._failed(h)
        h.client.fail["upsert_endpoint"] = RuntimeError("still cannot build")
        self._change(h, 90)                                  # first retry: fails
        clock.advance(10)
        self._change(h, 40)                                  # dropped by the rate limit
        h.client.fail.pop("upsert_endpoint")
        h.bridge.health_tick()
        assert h.client.names().count("upsert_endpoint") == 1, "not before the window has passed"
        clock.advance(61)
        for _ in range(3):
            h.bridge.health_tick()
        upserts = [c for c in h.client.calls if c[0] == "upsert_endpoint"]
        assert len(upserts) == 2, "exactly one later retry, no further change needed"
        assert upserts[-1][1].states.get("level") == 40, "built from the CURRENT state"

    def test_t3_a_quiet_device_is_retried_in_the_background_every_five_minutes(self, bridge_mod, h):
        clock = self._failed(h)
        h.client.fail["upsert_endpoint"] = RuntimeError("still cannot build")
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL - 1)
        h.bridge.health_tick()
        assert "upsert_endpoint" not in h.client.names()
        clock.advance(2)
        h.bridge.health_tick()
        assert h.client.names().count("upsert_endpoint") == 1
        h.bridge.health_tick()
        assert h.client.names().count("upsert_endpoint") == 1, "and not again inside the interval"
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL + 1)
        h.bridge.health_tick()
        assert h.client.names().count("upsert_endpoint") == 2

    def test_t3_a_rekey_failure_is_never_background_retried(self, bridge_mod, h):
        h.bridge._now = Clock()
        h.client.status = status([failure(stage="rekey", live=True)], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        h.bridge._now.advance(10 * bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL)
        h.bridge.health_tick()
        assert "upsert_endpoint" not in h.client.names()

    def test_t4_the_in_flight_gate_with_a_runtime_that_does_not_complete(self, h):
        clock = self._failed(h)
        runtime = DeferredRuntime()
        h.bridge._runtime = runtime
        self._change(h, 90)
        clock.advance(120)
        self._change(h, 10)
        retries = [c for c in runtime.submitted if "_retry" in getattr(c, "__qualname__", "")]
        for coro in runtime.submitted:
            coro.close()
        assert len(retries) == 1, [getattr(c, "__qualname__", c) for c in runtime.submitted]

    def test_t10_the_sixty_second_boundary(self, h):
        clock = self._failed(h)
        h.client.fail["upsert_endpoint"] = ConnectionError("down")
        self._change(h, 90)
        clock.advance(59.9)
        self._change(h, 91)
        assert h.client.names().count("upsert_endpoint") == 1
        clock.advance(0.1)
        self._change(h, 92)
        assert h.client.names().count("upsert_endpoint") == 2

    def test_t10_a_spec_that_cannot_be_built_releases_the_gate_without_burning_the_window(
            self, h, monkeypatch):
        self._failed(h)
        monkeypatch.setattr(h.bridge, "_spec_for", lambda entry: None)
        self._change(h, 90)
        assert "upsert_endpoint" not in h.client.names()
        monkeypatch.undo()
        self._change(h, 91)
        assert h.client.names().count("upsert_endpoint") == 1, "no 60 s penalty for a non-attempt"

    def test_t10_recovery_clears_the_retry_clock(self, h):
        self._failed(h)
        h.client.fail["upsert_endpoint"] = ConnectionError("down")
        self._change(h, 90)
        assert 102 in h.bridge._retry_last
        h.bridge._apply_export_failures(status([], endpoints=[101, 102]))
        assert 102 not in h.bridge._retry_last and 102 not in h.bridge._failure_seen


class TestFailureNames:
    def test_t8_the_indigo_device_name_wins_over_the_nodes_label(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(102, label="Stale Label")]))
        said = warnings_of(mock_logger)
        assert '"Hall Dimmer" (Indigo device 102)' in said and "Stale Label" not in said

    def test_t8_falls_back_to_the_label_then_to_unnamed(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(555, label="Stale Label")]))
        assert '"Stale Label" (Indigo device 555)' in warnings_of(mock_logger)
        h.bridge._apply_export_failures(status([failure(556, label="")]))
        assert '"unnamed device" (Indigo device 556)' in warnings_of(mock_logger)

    def test_t8_a_failing_lookup_falls_back_to_the_label(self, h, mock_logger, monkeypatch):
        monkeypatch.setattr(h.bridge, "_device_getter", lambda device_id: 1 / 0)
        h.bridge._apply_export_failures(status([failure(102, label="Stale Label")]))
        assert '"Stale Label" (Indigo device 102)' in warnings_of(mock_logger)


class TestMigrateChain:
    def test_t9_reattach_then_the_accessor_the_migrate_uses_reports_the_rekey(
            self, bridge_mod, mock_logger, devices):
        devices.add(RelayDevice(106, "Garage Plug"))
        harness = Harness(bridge_mod, mock_logger, devices, [ExportEntry(101, "onOffPlugInUnit")])
        harness.start()
        harness.store.replace_all([ExportEntry(106, "onOffPlugInUnit", published_as="indigo-101")])
        harness.client.status = status(
            [failure(106, stage="rekey", live=True, published_as="indigo-101", label="Garage Plug")],
            endpoints=[101])
        assert harness.bridge.reattach() is True
        found = harness.bridge.failures_for(device_id=106, published_as="indigo-101")
        assert [f.stage for f in found] == ["rekey"]
        assert harness.bridge.failure_report_state() == "complete"


class TestRefusedTextsMore:
    def test_t10_the_generic_internal_branch_carries_the_older_node_note(self, h, mock_logger):
        h.client.hello = SimpleNamespace(bridge_version="0.18.0")
        h.bridge._on_attach_refused(bridge_protocol.ERR_INTERNAL, "boom")
        assert "stop at the first device they cannot build" in errors_of(mock_logger)


# ---------------------------------------------------------------------------
# Review round 3
# ---------------------------------------------------------------------------
class TestDirtyWindowAndStoreRecheck:
    def _failed(self, h):
        h.bridge._now = Clock()
        h.client.status = status([failure()], endpoints=[101])
        h.bridge._apply_export_failures(h.client.status)
        return h.bridge._now

    def test_r3_1_a_change_during_the_background_build_is_followed(self, bridge_mod, h):
        clock = self._failed(h)
        real = h.bridge._spec_for
        fired = []

        def spec(entry, failed_lookups=None):
            built = real(entry, failed_lookups)
            if not fired and entry.indigo_device_id == 102:
                fired.append(1)
                h.devices[102].brightness = 77      # lands AFTER the device was read for this spec
                h.bridge.device_updated(_dim(0), _dim(77))
            return built

        h.bridge._spec_for = spec
        sent = []
        orig = h.client.upsert_endpoint

        async def upsert(spec_, timeout=None):
            sent.append(dict(spec_.states))
            return await orig(spec_, timeout)

        h.client.upsert_endpoint = upsert
        clock.advance(bridge_mod.EXPORT_BACKGROUND_RETRY_INTERVAL + 1)
        h.bridge.health_tick()
        assert len(sent) == 2, f"the change that arrived during the build was dropped: {sent}"
        assert sent[-1]["level"] == 77

    def test_r3_1_a_change_between_the_foreground_build_and_the_coroutine_start_is_followed(self, h):
        import asyncio
        clock = self._failed(h)
        captured = []
        h.bridge._fire = lambda coro, what, lost="": captured.append(coro) or True
        h.devices[102].brightness = 90
        h.bridge.device_updated(_dim(0), _dim(90))          # builds the spec, queues the retry
        assert len(captured) == 1
        h.devices[102].brightness = 77
        h.bridge.device_updated(_dim(0), _dim(77))          # in flight: marks dirty
        del h.bridge._fire                                  # the follow-up goes through the real one
        sent = []
        orig = h.client.upsert_endpoint

        async def upsert(spec_, timeout=None):
            sent.append(dict(spec_.states))
            return await orig(spec_, timeout)

        h.client.upsert_endpoint = upsert
        asyncio.run(captured[0])
        assert [s_["level"] for s_ in sent] == [90, 77]
        assert clock is not None

    def test_r3_3_a_device_un_exported_before_the_upsert_is_not_re_created(self, h):
        import asyncio
        self._failed(h)
        captured = []
        h.bridge._fire = lambda coro, what, lost="": captured.append(coro) or True
        h.devices[102].brightness = 90
        h.bridge.device_updated(_dim(0), _dim(90))
        h.store.remove(102)                                 # un-exported between build and send
        asyncio.run(captured[0])
        assert "upsert_endpoint" not in h.client.names()
        assert 102 not in h.bridge._retry_inflight

    def test_r3_6_a_failing_foreground_build_releases_the_in_flight_mark(self, h, monkeypatch):
        self._failed(h)

        def boom(device_id):
            raise RuntimeError("build failed")

        monkeypatch.setattr(h.bridge, "_spec_for_device", boom)
        with pytest.raises(RuntimeError):
            h.bridge._retry_failed_export(h.client, 102)
        assert 102 not in h.bridge._retry_inflight


class TestLookupRereadAndReattach:
    def test_r3_2b_one_failed_read_is_re_read_before_giving_up(self, h, mock_logger):
        calls = []

        def lookup(device_id):
            calls.append(device_id)
            if device_id == 102 and calls.count(102) == 1:
                raise RuntimeError("transient IPC hiccup")
            return h.devices[device_id]

        h.bridge._device_lookup = lookup
        specs, incomplete = h.bridge.endpoint_specs_checked()
        assert sorted(spec.indigo_device_id for spec in specs) == [101, 102]
        assert incomplete is False
        assert "could not read Indigo device" not in warnings_of(mock_logger)

    def test_r3_2c_a_migrate_reattach_with_an_incomplete_list_is_not_sent(self, h, mock_logger):
        def lookup(device_id):
            if device_id == 102:
                raise RuntimeError("IPC lost")
            return h.devices[device_id]

        h.bridge._device_lookup = lookup
        h.client.status = status([], endpoints=[101])
        assert h.bridge.reattach() is False
        assert "attach" not in h.client.names(), "a list missing a device would withdraw its accessory"
        assert "migrate reattach NOT SENT" in errors_of(mock_logger)

    def test_r3_2d_every_entry_failing_the_lookup_is_said_plainly(self, h, mock_logger):
        def lookup(device_id):
            raise RuntimeError("IPC lost")

        h.bridge._device_lookup = lookup
        h.bridge.endpoint_specs()
        said = warnings_of(mock_logger)
        assert "Indigo could not be read for 2 of the 2 device(s)" in said
        assert "Indigo could not be read for it" in said


class TestStopRaceAndLatchMode:
    def test_r4_1_the_stop_tail_is_main_s_never_starting_a_client_from_the_loop(
            self, bridge_mod, mock_logger, devices):
        """An export landing in the stop window is the pre-existing race (left, commented): the
        tail must NOT call `start()` from the loop thread, where it would race an Indigo-thread one."""
        h = Harness(bridge_mod, mock_logger, devices, [])
        h.start()
        h.client.attached = True
        h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 1
        real_stop_soon = h.bridge._stop_soon

        def racing_stop_soon(why):
            h.store.upsert(ExportEntry(101, "onOffLight"))
            real_stop_soon(why)

        h.bridge._stop_soon = racing_stop_soon
        built_before = len(h.clients)
        h.bridge._on_attached(status([]), carried_replace_all=True)
        assert len(h.clients) == built_before, "no client may be built from the loop thread"
        assert not hasattr(h.bridge, "_stop_agent_if_unused")

    def test_r3_5_the_last_thing_said_about_the_retry_mode_stays_true(
            self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices, [])
        h.start()
        h.bridge._now = Clock()
        h.client.attached = True
        h.prefs[bridge_mod.PREF_PENDING_REPLACE_ALL] = 2
        h.client.status = status([failure(101, stage="remove", live=True)])
        h.bridge._on_attached(h.client.status, carried_replace_all=True)
        assert "about every 5 minutes" in warnings_of(mock_logger)
        h.store.upsert(ExportEntry(101, "onOffLight"))             # the user exports a device
        h.bridge.health_tick()
        assert warnings_of(mock_logger).rstrip().endswith("when the plugin next starts.")
        h.store.remove(101)
        h.bridge.health_tick()
        assert warnings_of(mock_logger).rstrip().endswith("and at every reconnect.")


class TestRound4:
    def test_r4_2_a_refused_migrate_does_not_claim_everything_is_being_removed(
            self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices,
                    [ExportEntry(101, "onOffLight"), ExportEntry(102, "dimmableLight")])
        h.start()
        h.client.attached = True

        def boom(_id):
            raise RuntimeError("IPC timeout")

        h.bridge._device_lookup = boom
        assert h.bridge.reattach() is False
        assert "NONE of the" not in warnings_of(mock_logger)
        assert "attach" not in h.client.names()
        # ...and its latch did not swallow the warning for the handshake that really sends [].
        assert h.bridge.endpoint_specs() == []
        said = warnings_of(mock_logger)
        assert "Indigo could not be read for 2 of the 2 device(s)" in said
        assert "The devices and the export list are fine" in said
        assert "putting the devices right" not in said

    def test_r4_3_the_refused_migrate_text_is_true_about_reconnects(
            self, bridge_mod, mock_logger, devices):
        h = Harness(bridge_mod, mock_logger, devices, [ExportEntry(102, "dimmableLight")])
        h.start()
        h.client.attached = True
        h.bridge._device_lookup = lambda _id: (_ for _ in ()).throw(RuntimeError("IPC timeout"))
        h.bridge.reattach()
        said = errors_of(mock_logger)
        assert "NOT told and no reconnect is coming on its own" in said
        assert "stays driven by the old device" in said and "Reload the plugin" in said
        assert "catches up at the next reconnect" not in said


class TestSingleOperationFailureLine:
    """A failed single upsert or removal ALWAYS logs one warning of its own (a hardware run on
    2026-12-02 showed it beside the per-device "export problem" line). That line is the only one
    guaranteed to exist: the per-device line comes from the next status poll, is latched on
    ``(stage, live)`` and needs ``get_status`` to work. So the generic line stays, and what it says
    must be true for THIS failure: whether the device has an endpoint, whether the node records
    failures (0.19.0+) and whether the error is one it records."""

    INTERNAL = bridge_protocol.ERR_INTERNAL
    NO_ENDPOINT = "The device is not exported"

    def _node(self, h, version):
        h.client.hello = None if version is None else SimpleNamespace(bridge_version=version)

    def _fail_upsert(self, h, exc):
        h.client.fail["upsert_endpoint"] = exc
        h.bridge.upsert(102)

    def _internal(self, text="injected fault"):
        return bridge_protocol.BridgeProtocolError(self.INTERNAL, text)

    def test_a_failed_create_on_a_current_node_says_what_happens_next(self, h, mock_logger):
        import export_bridge
        self._node(h, "0.19.0")
        self._fail_upsert(h, self._internal())
        said = warnings_of(mock_logger)
        assert "upsert_endpoint dev 102 failed" in said
        assert "not exported until the next reconnect" not in said          # the false claim
        assert "If the bridge node reports it as failed, the plugin names it in a following line" in said
        assert "retries the create when the device changes" in said
        assert "every %d seconds" % export_bridge.EXPORT_RETRY_INTERVAL in said
        assert "every %d minutes" % (export_bridge.EXPORT_BACKGROUND_RETRY_INTERVAL // 60) in said

    def test_a_timeout_on_an_older_node_keeps_the_plain_tail_with_no_retry_promise(self, h, mock_logger):
        self._node(h, "0.18.0")
        self._fail_upsert(h, TimeoutError("no answer"))
        said = warnings_of(mock_logger)
        assert "The device is not exported until the next reconnect/attach." in said
        assert "retries" not in said

    def test_a_prerelease_of_0_19_0_is_treated_as_0_19_0(self, h, mock_logger):
        self._node(h, "0.19.0-rc.1")
        self._fail_upsert(h, self._internal())
        assert "retries the create" in warnings_of(mock_logger)

    def test_a_create_with_no_answer_says_the_same(self, h, mock_logger):
        self._node(h, "0.19.0")
        self._fail_upsert(h, TimeoutError("no answer"))
        said = warnings_of(mock_logger)
        assert "upsert_endpoint dev 102 failed" in said and "retries the create" in said

    @pytest.mark.parametrize("version", ["0.18.0", "0.17.5", None, "garbage"])
    def test_a_node_that_does_not_record_failures_keeps_the_reconnect_text(
            self, h, mock_logger, version):
        """Older or unknown node: nothing records or retries it, so "next reconnect" is true."""
        self._node(h, version)
        self._fail_upsert(h, self._internal("boom"))
        said = warnings_of(mock_logger)
        assert "upsert_endpoint dev 102 failed" in said
        assert "The device is not exported until the next reconnect/attach." in said
        assert "retries" not in said

    def test_a_refusal_the_node_does_not_record_keeps_the_reconnect_text(self, h, mock_logger):
        """`role_change` is refused before anything is recorded: nobody retries it."""
        self._node(h, "0.19.0")
        self._fail_upsert(h, bridge_protocol.BridgeProtocolError(bridge_protocol.ERR_ROLE_CHANGE, "no"))
        said = warnings_of(mock_logger)
        assert "The device is not exported until the next reconnect/attach." in said
        assert "retries" not in said

    def test_a_failed_update_of_an_exported_device_does_not_say_not_exported_or_promise_a_retry(
            self, h, mock_logger):
        """A rename or spec change on a device that HAS an endpoint: update failures are never retried."""
        self._node(h, "0.19.0")
        h.bridge._apply_export_failures(status([], endpoints=[102]))      # 102 has an endpoint
        self._fail_upsert(h, self._internal("update refused"))
        said = warnings_of(mock_logger)
        assert "upsert_endpoint dev 102 failed" in said
        assert "The accessory stays as it was in your ecosystems; the change is applied at the " \
               "next reconnect/attach." in said
        assert "not exported" not in said and "retries" not in said

    def test_a_second_failure_for_an_identity_already_named_still_warns(self, h, mock_logger):
        """The per-device line is latched on (stage, live): a second failure with the same
        signature says nothing new there, so this line is the only report of it."""
        self._node(h, "0.19.0")
        h.bridge._apply_export_failures(status([failure(reason="first")]))
        self._fail_upsert(h, self._internal("second, different fault"))
        h.bridge._apply_export_failures(status([failure(reason="second, different fault")]))
        assert "second, different fault" in warnings_of(mock_logger)

    def test_a_failure_still_warns_when_the_status_poll_never_succeeds(self, h, mock_logger):
        self._node(h, "0.19.0")
        self._fail_upsert(h, self._internal("injected"))
        h.client.fail["get_status"] = TimeoutError()
        for _ in range(3):
            h.bridge.health_tick()
        assert "get_status" in h.client.names()                 # the poll really ran, and failed
        said = warnings_of(mock_logger)
        assert "upsert_endpoint dev 102 failed" in said and "export problem" not in said

    def test_the_per_device_line_and_the_generic_line_are_both_true_lines(self, h, mock_logger):
        self._node(h, "0.19.0")
        self._fail_upsert(h, self._internal())
        h.client.status = status([failure()])
        h.bridge.health_tick()                                  # the real path: the status poll
        said = warnings_of(mock_logger)
        assert said.count("export problem") == 1 and "failed —" in said

    @pytest.mark.parametrize("version", ["0.19.0", "0.18.0", None])
    def test_a_failed_removal_says_when_it_is_removed(self, h, mock_logger, version):
        self._node(h, version)
        h.client.fail["remove_endpoint"] = self._internal("endpoint 102 failed to close")
        h.bridge.remove(102)
        said = warnings_of(mock_logger)
        assert "remove_endpoint dev 102 failed" in said
        assert "The accessory may still be in your ecosystems; it is removed at the next " \
               "reconnect/attach or when the plugin next starts." in said

    def test_other_failed_operations_keep_their_plain_warning(self, h, mock_logger):
        self._node(h, "0.19.0")
        h.bridge._log_future(_failed(self._internal("x")), "set_state dev 102")
        said = warnings_of(mock_logger)
        assert "set_state dev 102 failed" in said and "reconnect" not in said


def _failed(exc):
    from concurrent.futures import Future
    fut = Future()
    fut.set_exception(exc)
    return fut


class TestFailedRemovalSaysWhenItIsTriedAgain:
    """A removal that fails while other devices stay exported is not retried by the 5-minute poll
    (that is only for an un-export of every device). It waits for the next reconnect or plugin start,
    and the one warning that names it must say so."""

    def test_the_removal_warning_says_it_waits_for_a_reconnect_while_others_are_exported(
            self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="remove", live=True)], endpoints=[101]))
        said = warnings_of(mock_logger)
        assert "could not be removed" in said
        assert "tried again at the next reconnect or when the plugin next starts" in said
        assert "minutes" not in said.split("export problem", 1)[1]

    def test_it_is_said_once_with_the_warning_not_at_every_poll(self, h, mock_logger):
        for _ in range(4):
            h.bridge._apply_export_failures(
                status([failure(stage="remove", live=True)], endpoints=[101]))
        said = warnings_of(mock_logger)
        assert said.count("export problem") == 1
        assert said.count("next reconnect or when the plugin next starts") == 1

    def test_other_stages_do_not_claim_a_retry_time(self, h, mock_logger):
        h.bridge._apply_export_failures(status([failure(stage="update", live=True)], endpoints=[101]))
        assert "next reconnect or when the plugin next starts" not in warnings_of(mock_logger)

    def test_an_owed_un_export_is_left_to_its_own_warning(self, h, mock_logger):
        """While the un-export debt is owed `_say_un_export_stuck` follows with the mode text:
        saying it twice would be noise."""
        h.bridge._record_pending_replace_all(1)
        h.bridge._apply_export_failures(status([failure(stage="remove", live=True)], endpoints=[101]))
        assert "next reconnect or when the plugin next starts" not in warnings_of(mock_logger)

    def test_the_note_is_not_lost_with_the_batch_when_reading_the_debt_raises(
            self, h, mock_logger, monkeypatch):
        """A note is decoration: a prefs read that raises must not drop the warning (or later ones)."""
        def boom():
            raise RuntimeError("prefs unreadable")
        monkeypatch.setattr(h.bridge, "_pending_replace_all", boom)
        h.bridge._apply_export_failures(
            status([failure(stage="remove", live=True), failure(101, stage="create")], endpoints=[]))
        said = warnings_of(mock_logger)
        assert said.count("export problem") == 2
        assert "next reconnect or when the plugin next starts" not in said

    def test_an_empty_store_without_a_debt_adds_no_retry_note(self, h, mock_logger):
        """No client runs with nothing exported and nothing retries a removal without a debt: the
        warning says nothing about a retry rather than something untrue."""
        for device_id in list(h.bridge._store.ids()):
            h.bridge._store.remove(device_id)
        assert len(h.bridge._store) == 0
        h.bridge._apply_export_failures(status([failure(stage="remove", live=True)]))
        said = warnings_of(mock_logger)
        assert "could not be removed" in said
        assert "tried again" not in said and "minutes" not in said
