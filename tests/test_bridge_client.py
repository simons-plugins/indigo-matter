"""E1: the bridge-node WS client — handshake, commands, events, reconnect.

Driven against the in-process FakeWebSocket (no Node process), in the same
``asyncio.run``-per-scenario style as ``test_matter_client.py``: the workspace's
framework Python has no pytest-asyncio.

Request/response shapes are asserted against the golden frames shared with the
bridge node's TypeScript suite (BRIDGE_PROTOCOL §7), not against restated dicts.
References to ``§N`` are BRIDGE_PROTOCOL.md sections.
"""
from __future__ import annotations

import asyncio

import pytest

import bridge_client
import bridge_protocol
from bridge_client import BridgeClient
from bridge_protocol import EndpointSpec
from matter_client import MatterClient
from protocol import Protocol

from conftest import load_bridge_frames
from fakes import FakeWebSocket, returns

FRAMES = load_bridge_frames()
#: Every request/response exchange in the golden file, keyed by name.
#: Which section a frame sits in ("pending" or top level) is a statement about
#: what the BRIDGE NODE implements — E3 promoted the endpoint-CRUD frames when
#: it grew their handlers — and says nothing about the plugin-side client these
#: tests drive, which has spoken all of them since E1.
EXCHANGES = {
    **{k: v for k, v in FRAMES.items() if isinstance(v, dict) and "request" in v},
    **{k: v for k, v in FRAMES["pending"].items() if not k.startswith("_")},
}

HELLO = FRAMES["handshake"]
SKEWED_HELLO = {**HELLO, "protocolVersion": bridge_protocol.PROTOCOL_VERSION + 1}
#: The DANGEROUS direction, and the one 2026.21.0's v1 → v2 bump actually
#: produces in the field: launchd keeps the OLD node alive across a plugin
#: update (PRD §4.2 PM-B), so the node is behind, not ahead. Skew must fail
#: closed identically both ways — an old node silently ignores `publishedAs`
#: and publishes the default identity, i.e. a duplicate accessory in every
#: paired ecosystem (PR5 design E9).
OLD_NODE_HELLO = {**HELLO, "protocolVersion": bridge_protocol.PROTOCOL_VERSION - 1}

#: Golden responses keyed by the command that provokes them.
RESPONSES = {
    bridge_protocol.CMD_ATTACH: FRAMES["attach"]["response"],
    bridge_protocol.CMD_GET_STATUS: FRAMES["get_status"]["response"],
    bridge_protocol.CMD_GET_PAIRING: FRAMES["get_pairing_commissioned"]["response"],
    bridge_protocol.CMD_OPEN_WINDOW: FRAMES["open_commissioning_window"]["response"],
    bridge_protocol.CMD_UPSERT_ENDPOINT: EXCHANGES["upsert_endpoint"]["response"],
    bridge_protocol.CMD_REMOVE_ENDPOINT: EXCHANGES["remove_endpoint"]["response"],
    bridge_protocol.CMD_SET_STATE: EXCHANGES["set_state"]["response"],
    bridge_protocol.CMD_SET_REACHABLE: EXCHANGES["set_reachable"]["response"],
    bridge_protocol.CMD_REMOVE_FABRIC: EXCHANGES["remove_fabric"]["response"],
    bridge_protocol.CMD_FACTORY_RESET: EXCHANGES["factory_reset"]["response"],
    bridge_protocol.CMD_REBUILD_ENDPOINT_MAP: EXCHANGES["rebuild_endpoint_map"]["response"],
    bridge_protocol.CMD_COMMAND_BEGIN: EXCHANGES["command_begin_accepted"]["response"],
    bridge_protocol.CMD_COMMAND_RESULT: EXCHANGES["command_result_accepted"]["response"],
}

KITCHEN_LAMP = EndpointSpec(
    indigo_device_id=123456789, role="onOffLight", label="Kitchen Lamp",
    reachable=True, states={"onOff": True}, options={},
)


def run(coro):
    return asyncio.run(coro)


def golden_responder(overrides=None, silent=()):
    """Answer each command with its golden response (message_id substituted)."""
    table = {**RESPONSES, **(overrides or {})}

    def _respond(frame: dict) -> list:
        command = frame["command"]
        if command in silent:
            return []
        body = table.get(command)
        if body is None:
            return [{"message_id": frame["message_id"], "result": None}]
        return [{**body, "message_id": frame["message_id"]}]

    return _respond


def _fake(**kw) -> FakeWebSocket:
    kw.setdefault("responder", golden_responder())
    kw.setdefault("handshake", HELLO)
    return FakeWebSocket(**kw)


def _client(mock_logger, fake, **kw) -> BridgeClient:
    kw.setdefault("plugin_version", "2026.8.1")
    kw.setdefault("connect", lambda uri: returns(fake))
    return BridgeClient(mock_logger, {}, **kw)


def sent(fake: FakeWebSocket, command: str) -> dict:
    frames = [f for f in fake.sent if f.get("command") == command]
    assert frames, f"no {command} frame sent (saw {fake.sent_commands()})"
    return frames[-1]


async def settle(predicate, tries: int = 100) -> None:
    """Yield to the loop until ``predicate`` holds (or give up)."""
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)


class TestHandshake:
    """§2 — hello, then attach, or nothing at all."""

    def test_attaches_and_delivers_the_status_report(self, mock_logger):
        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [KITCHEN_LAMP],
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)

            frame = sent(fake, bridge_protocol.CMD_ATTACH)
            assert frame["args"]["protocolVersion"] == bridge_protocol.PROTOCOL_VERSION
            assert frame["args"]["pluginVersion"] == "2026.8.1"
            assert frame["args"]["endpoints"] == [KITCHEN_LAMP.to_wire()]
            # §3.1: no intent flag unless the caller deliberately empties the set.
            assert bridge_protocol.ARG_INTENT not in frame["args"]

            assert attached, "on_attached never fired"
            # The golden attach answers the golden attach REQUEST, which carries
            # `endpoints: []` — so the lawful §3.1 answer is an empty live set.
            assert attached[0].endpoint_count == 0
            assert client.status is attached[0]
            assert client.attached, "a successful attach is what `attached` means"
            assert client.hello.bridge_version == HELLO["bridgeVersion"]

            await client.close()
            task.cancel()
        run(scenario())

    def test_version_skew_refuses_to_attach_and_stops_reconnecting(self, mock_logger):
        # §2 + invariant 6.5: skew fails closed — no attach, no retry, pairings
        # untouched. The user is told what the plugin NEEDS (the paired
        # bridge-node release, via the install menu); the plugin does not sit
        # in a reconnect loop pretending it might get better.
        async def scenario():
            skews = []
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)
                await asyncio.sleep(0)

            fake = _fake(handshake=SKEWED_HELLO)
            client = _client(mock_logger, fake, on_version_skew=skews.append, sleep=fake_sleep)
            await asyncio.wait_for(client.run(), timeout=2)  # returns; does not loop

            assert client.halted
            assert not client.connected
            assert delays == [], "a skewed node must not be retried"
            assert bridge_protocol.CMD_ATTACH not in fake.sent_commands()
            assert skews and skews[0].protocol_version == SKEWED_HELLO["protocolVersion"]
            assert skews[0].bridge_version == HELLO["bridgeVersion"]
            mock_logger.error.assert_called()

            client.resume()          # the paired node was installed; retries allowed again
            assert not client.halted
        run(scenario())

    def test_an_OLDER_node_fails_closed_the_same_way(self, mock_logger):
        """The direction that actually happens (PR5 design E9): launchd keeps
        the old node across a plugin update, so the node is BEHIND. An older
        node silently ignores `publishedAs` and publishes the default identity
        — a duplicate accessory in every paired ecosystem — so refusing is the
        whole safety property, and `!=` must not have been written `<`."""
        async def scenario():
            skews = []
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)
                await asyncio.sleep(0)

            fake = _fake(handshake=OLD_NODE_HELLO)
            client = _client(mock_logger, fake, on_version_skew=skews.append, sleep=fake_sleep)
            await asyncio.wait_for(client.run(), timeout=2)

            assert client.halted and client.halted_reason == "version_skew"
            assert delays == [], "an older node must not be retried either"
            assert bridge_protocol.CMD_ATTACH not in fake.sent_commands()
            assert skews and skews[0].protocol_version == OLD_NODE_HELLO["protocolVersion"]
            said = logged(mock_logger, "error")
            assert "Install/update the Matter bridge" in said
            assert "paired bridge-node release" in said
        run(scenario())

    def test_non_hello_first_frame_is_refused(self, mock_logger):
        async def scenario():
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)
                await asyncio.sleep(0)

            fake = _fake(handshake={"greeting": "hi"})
            client = _client(mock_logger, fake, sleep=fake_sleep)
            task = asyncio.create_task(client.run())
            await settle(lambda: delays)
            assert bridge_protocol.CMD_ATTACH not in fake.sent_commands()
            assert not client.connected
            await client.close()
            task.cancel()
        run(scenario())

    def test_reconnect_reattaches_with_a_fresh_endpoint_list(self, mock_logger):
        # PRD §5.4: every connection is a full reconcile, so the list must be read
        # again — the allow-list may have changed while the socket was down.
        async def scenario():
            allow_list = [KITCHEN_LAMP]
            fakes = [_fake(), _fake()]
            index = {"i": 0}

            def connect(_uri):
                i = index["i"]
                index["i"] += 1
                return returns(fakes[min(i, len(fakes) - 1)])

            async def fake_sleep(_delay):
                await asyncio.sleep(0)

            client = _client(mock_logger, fakes[0], connect=connect,
                             endpoint_provider=lambda: list(allow_list), sleep=fake_sleep)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            allow_list.append(EndpointSpec(indigo_device_id=123456790, role="doorLock",
                                           label="Front Door", states={"locked": True}))
            await fakes[0].close()   # drop → backoff → reconnect
            await settle(lambda: bridge_protocol.CMD_ATTACH in fakes[1].sent_commands())

            second = sent(fakes[1], bridge_protocol.CMD_ATTACH)
            assert [ep["indigoDeviceId"] for ep in second["args"]["endpoints"]] == [123456789, 123456790]

            await client.close()
            task.cancel()
        run(scenario())

    def test_attach_replace_all_is_opt_in(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake, endpoint_provider=lambda: [KITCHEN_LAMP])
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            await client.attach([], replace_all=True)   # the §7 allow-list-emptied path
            frame = sent(fake, bridge_protocol.CMD_ATTACH)
            assert frame["args"]["endpoints"] == []
            assert frame["args"][bridge_protocol.ARG_INTENT] == bridge_protocol.INTENT_REPLACE_ALL

            await client.close()
            task.cancel()
        run(scenario())


class TestCommands:
    """§3 — each method's request and parsed result against the golden frames."""

    def _exchange(self, mock_logger, call, key, section):
        """Run ``call`` on a connected client and check it against fixture ``key``."""
        captured = {}

        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            captured["result"] = await call(client)
            expected = section[key]["request"]
            frame = sent(fake, expected["command"])
            assert frame["args"] == expected["args"]
            await client.close()
            task.cancel()
        run(scenario())
        return captured["result"]

    def test_upsert_endpoint(self, mock_logger):
        result = self._exchange(
            mock_logger, lambda c: c.upsert_endpoint(KITCHEN_LAMP), "upsert_endpoint", EXCHANGES)
        assert result == 2

    def test_upsert_endpoint_accepts_a_wire_dict(self, mock_logger):
        wire = EXCHANGES["upsert_endpoint"]["request"]["args"]["endpoint"]
        assert self._exchange(mock_logger, lambda c: c.upsert_endpoint(wire),
                              "upsert_endpoint", EXCHANGES) == 2

    def test_remove_endpoint(self, mock_logger):
        assert self._exchange(mock_logger, lambda c: c.remove_endpoint(123456789),
                              "remove_endpoint", EXCHANGES) is True

    def test_remove_endpoint_absent_is_not_an_error(self, mock_logger):
        # §3.3: idempotent — removing what is not there succeeds with removed=false.
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_REMOVE_ENDPOINT: EXCHANGES["remove_endpoint_absent"]["response"]}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            assert await client.remove_endpoint(123456791) is False
            await client.close()
            task.cancel()
        run(scenario())

    def test_set_reachable(self, mock_logger):
        self._exchange(mock_logger, lambda c: c.set_reachable(123456789, False),
                       "set_reachable", EXCHANGES)

    def test_get_status(self, mock_logger):
        status = self._exchange(mock_logger, lambda c: c.get_status(), "get_status", FRAMES)
        assert status.endpoint_count == 2
        assert status.endpoints[0].role == "onOffLight"

    def test_get_pairing(self, mock_logger):
        pairing = self._exchange(mock_logger, lambda c: c.get_pairing(),
                                 "get_pairing_commissioned", FRAMES)
        assert pairing.commissioned is True
        assert pairing.manual_pairing_code is None
        assert pairing.fabrics[0].label == "Apple Home"

    def test_open_commissioning_window(self, mock_logger):
        window = self._exchange(mock_logger, lambda c: c.open_commissioning_window(900),
                                "open_commissioning_window", FRAMES)
        assert window.qr_pairing_code.startswith("MT:")

    def test_open_commissioning_window_defaults_to_the_matter_maximum(self, mock_logger):
        self._exchange(mock_logger, lambda c: c.open_commissioning_window(),
                       "open_commissioning_window", FRAMES)

    def test_remove_fabric(self, mock_logger):
        self._exchange(mock_logger, lambda c: c.remove_fabric(2), "remove_fabric", EXCHANGES)

    def test_factory_reset_preserves_endpoint_numbers_by_default(self, mock_logger):
        self._exchange(mock_logger, lambda c: c.factory_reset(), "factory_reset", EXCHANGES)

    def test_factory_reset_can_discard_the_map(self, mock_logger):
        self._exchange(mock_logger, lambda c: c.factory_reset(False),
                       "factory_reset_discard_map", EXCHANGES)

    def test_rebuild_endpoint_map(self, mock_logger):
        status = self._exchange(mock_logger, lambda c: c.rebuild_endpoint_map(),
                                "rebuild_endpoint_map", EXCHANGES)
        assert status.endpoint_count == 2
        # The fixture depicts a post-storage-loss node, so its numbers differ
        # from attach's — §3.11 records, it does not reallocate.
        assert status.endpoints[1].endpoint_number == 5

    def test_error_response_raises(self, mock_logger):
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_UPSERT_ENDPOINT: EXCHANGES["upsert_endpoint_role_change"]["response"]}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            with pytest.raises(bridge_protocol.BridgeProtocolError) as excinfo:
                await client.upsert_endpoint(KITCHEN_LAMP)
            assert excinfo.value.code == bridge_protocol.ERR_ROLE_CHANGE
            await client.close()
            task.cancel()
        run(scenario())


class TestSetState:
    """§3.4 — fire-and-forget, because Indigo's device thread is on the line."""

    def test_returns_without_awaiting_a_response(self, mock_logger):
        async def scenario():
            # The node never answers set_state here: an awaiting implementation
            # would hang until its timeout, and the whole point is that it doesn't.
            fake = _fake(responder=golden_responder(silent=(bridge_protocol.CMD_SET_STATE,)))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            await asyncio.wait_for(client.set_state(123456789, {"onOff": True}), timeout=0.5)
            frame = sent(fake, bridge_protocol.CMD_SET_STATE)
            assert frame["args"] == EXCHANGES["set_state"]["request"]["args"]
            assert client._pending == {}, "set_state must not register a pending future"

            await client.close()
            task.cancel()
        run(scenario())

    def test_unmatched_error_response_is_logged(self, mock_logger):
        # §3.4: the response to a fire-and-forget request still arrives, and an
        # unnoticed failure looks exactly like "the ecosystem shows stale state".
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_SET_STATE: EXCHANGES["set_state_unknown_device"]["response"]}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)

            await client.set_state(123456791, {"onOff": True})
            await settle(lambda: mock_logger.warning.called)

            warnings = [str(call.args) for call in mock_logger.warning.call_args_list]
            assert any(bridge_protocol.ERR_UNKNOWN_DEVICE in text for text in warnings), warnings

            await client.close()
            task.cancel()
        run(scenario())

    def test_unmatched_success_response_is_not_a_warning(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            mock_logger.warning.reset_mock()

            await client.set_state(123456789, {"onOff": True})
            await settle(lambda: mock_logger.debug.called)
            assert not mock_logger.warning.called

            await client.close()
            task.cancel()
        run(scenario())

    def test_push_while_disconnected_is_dropped_not_raised(self, mock_logger):
        # §6.2: the node caches nothing across reconnects and attach re-delivers
        # the full state, so there is nothing to recover — and the device thread
        # must not eat an exception for a bridge that happens to be restarting.
        async def scenario():
            client = _client(mock_logger, _fake())
            await client.set_state(123456789, {"onOff": True})   # never ran run()
            mock_logger.debug.assert_called()
        run(scenario())


class TestEvents:
    """§5 — events reach the injected callbacks; unknown ones are logged."""

    def _push(self, mock_logger, frames, **callbacks):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake, **callbacks)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            for frame in frames:
                await fake.push_event(frame["event"], frame["data"])
            await settle(lambda: client.last_event_ts is not None)
            await asyncio.sleep(0.02)
            await client.close()
            task.cancel()
        run(scenario())

    def test_command_events_reach_on_command(self, mock_logger):
        received = []
        self._push(mock_logger,
                   [FRAMES["command_on_off"], FRAMES["command_set_level"], FRAMES["command_lock"]],
                   on_command=received.append)
        assert [(c.indigo_device_id, c.command, c.args) for c in received] == [
            (123456789, "onOff", {"value": True}),
            (123456789, "setLevel", {"level": 60}),
            (900007, "lock", {}),
        ]

    def test_fabric_events(self, mock_logger):
        changes, commissioned, decommissioned = [], [], []
        self._push(mock_logger,
                   [FRAMES["fabrics_changed_added"], FRAMES["commissioned"], FRAMES["decommissioned"]],
                   on_fabrics_changed=lambda fabrics, change: changes.append((fabrics, change)),
                   on_commissioned=lambda: commissioned.append(1),
                   on_decommissioned=lambda: decommissioned.append(1))
        assert changes and changes[0][1] == "added"
        assert changes[0][0][0].vendor_id == 4937
        assert commissioned == [1] and decommissioned == [1]

    def test_window_closed_carries_the_reason(self, mock_logger):
        reasons = []
        self._push(mock_logger,
                   [FRAMES["window_closed_expired"], FRAMES["window_closed_commissioned"]],
                   on_window_closed=reasons.append)
        assert reasons == ["expired", "commissioned"]

    def test_drift_detected(self, mock_logger):
        drifts = []
        self._push(mock_logger, [FRAMES["drift_detected"]], on_drift_detected=drifts.append)
        assert drifts and drifts[0][0].unique_id == "indigo-123456789"

    def test_unknown_event_is_logged_and_dropped(self, mock_logger):
        # §1: unknown events are logged and dropped, never fatal.
        self._push(mock_logger, [{"event": "teleported", "data": {}}])
        assert any("teleported" in str(call.args) for call in mock_logger.warning.call_args_list)

    def test_a_raising_callback_does_not_kill_the_loop(self, mock_logger):
        def boom(_command):
            raise RuntimeError("handler exploded")

        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake, on_command=boom)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await fake.push_event("command", FRAMES["command_on_off"]["data"])
            await settle(lambda: mock_logger.exception.called)
            assert client.connected            # still listening
            mock_logger.exception.assert_called()
            await client.close()
            task.cancel()
        run(scenario())


class TestTransport:
    """Behaviour inherited from WsJsonClient, asserted for this peer too."""

    def test_in_flight_request_fails_on_disconnect_instead_of_hanging(self, mock_logger):
        async def scenario():
            fake = _fake(responder=golden_responder(silent=(bridge_protocol.CMD_GET_STATUS,)))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            pending = asyncio.create_task(client.get_status())
            await asyncio.sleep(0.02)
            await fake.close()

            with pytest.raises(ConnectionError):
                await asyncio.wait_for(pending, timeout=2)

            await client.close()
            task.cancel()
        run(scenario())

    def test_request_when_disconnected_raises(self, mock_logger):
        async def scenario():
            client = _client(mock_logger, _fake())
            with pytest.raises(ConnectionError):
                await client.get_status()
        run(scenario())

    def test_on_disconnect_fires_only_on_a_real_drop(self, mock_logger):
        async def scenario():
            events = []
            fake = _fake()
            client = _client(mock_logger, fake, on_disconnect=lambda: events.append("down"),
                             sleep=lambda _d: asyncio.sleep(0))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await fake.close()
            await settle(lambda: events)
            assert events == ["down"]
            await client.close()
            task.cancel()
        run(scenario())

    def test_backoff_matches_the_controller_client(self, mock_logger):
        # One run loop, one backoff policy: min(2**attempt, 30). If the shared
        # base ever grows a peer-specific delay, this is what catches it.
        def _delays(factory):
            async def scenario():
                delays = []
                attempts = {"n": 0}

                async def fake_sleep(delay):
                    delays.append(delay)
                    if len(delays) >= 8:
                        await client.close()
                    await asyncio.sleep(0)

                def connect(_uri):
                    attempts["n"] += 1

                    async def boom():
                        raise ConnectionError("refused")
                    return boom()

                client = factory(connect, fake_sleep)
                await client.run()
                return delays
            return run(scenario())

        bridge = _delays(lambda connect, sleep: BridgeClient(
            mock_logger, {}, connect=connect, sleep=sleep))
        controller = _delays(lambda connect, sleep: MatterClient(
            Protocol(), mock_logger, {}, connect=connect, sleep=sleep))
        assert bridge == controller == [1, 2, 4, 8, 16, 30, 30, 30]

    def test_repeated_failure_diagnostic_fires_once_per_streak(self, mock_logger):
        async def scenario():
            calls = []
            attempts = {"n": 0}

            async def fake_sleep(_delay):
                if attempts["n"] >= 4:
                    await client.close()
                await asyncio.sleep(0)

            def connect(_uri):
                attempts["n"] += 1

                async def boom():
                    raise ConnectionError("refused")
                return boom()

            client = BridgeClient(mock_logger, {}, connect=connect, sleep=fake_sleep,
                                  on_repeated_failure=calls.append)
            await client.run()
            assert len(calls) == 1 and calls[0] >= 2
        run(scenario())


class TestUri:
    """Loopback only (§6.1), on the pref-configurable port (default 5581)."""

    def _uri(self, prefs):
        return BridgeClient(None, prefs, connect=lambda uri: None).uri

    def test_default_port(self):
        assert self._uri({}) == "ws://127.0.0.1:5581/"

    def test_configured_port(self):
        assert self._uri({"bridgeWsPort": "6000"}) == "ws://127.0.0.1:6000/"

    def test_blank_port_falls_back_to_the_default(self):
        # The controller client's field bug (blank pref → port 80) must not repeat.
        assert self._uri({"bridgeWsPort": ""}) == "ws://127.0.0.1:5581/"
        assert self._uri({"bridgeWsPort": " 5599 "}) == "ws://127.0.0.1:5599/"


def error_response(code: str, details: str = "because") -> dict:
    """An error frame body for ``golden_responder``'s override table (§1)."""
    return {"error_code": code, "details": details}


def logged(mock_logger, level: str) -> str:
    """Every argument of every call at ``level``, flattened for substring checks."""
    return " ".join(str(call) for call in getattr(mock_logger, level).call_args_list)


class TestAttachRefused:
    """§1.1 — the node can refuse an attach, and "retry in 1s" answers none of it.

    Before this, every refusal took the same path: the ``BridgeProtocolError``
    escaped the handshake, the run loop logged a bare traceback, and one second
    later the client attached again to be refused again — forever, for reasons a
    reconnect cannot change.
    """

    def _refuse(self, mock_logger, code, **kw):
        """Run a client against a node that refuses the handshake attach."""
        state = {}

        async def scenario():
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)
                await client.close()
                await asyncio.sleep(0)

            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_ATTACH: error_response(code, f"{code} details")}))
            client = _client(mock_logger, fake, sleep=fake_sleep, **kw)
            task = asyncio.create_task(client.run())
            # A halting refusal returns from run(); a recovery one keeps running.
            for _ in range(200):
                if task.done() or client.recovery:
                    break
                await asyncio.sleep(0.005)
            state.update(client=client, fake=fake, delays=delays, task=task)
            if not task.done():
                await client.close()
                task.cancel()
        run(scenario())
        return state

    def test_mass_removal_refused_halts_with_its_own_reason(self, mock_logger):
        # §3.1's guard fired: the node still serves endpoints and we asked it to
        # serve none. Attaching again with the same set gets the same answer.
        refusals = []
        state = self._refuse(mock_logger, bridge_protocol.ERR_MASS_REMOVAL_REFUSED,
                             on_attach_refused=lambda code, details: refusals.append((code, details)))
        client = state["client"]

        assert client.halted
        assert client.halted_reason == bridge_protocol.ERR_MASS_REMOVAL_REFUSED
        assert not client.attached
        assert state["delays"] == [], "a refusal that will repeat must not be retried"
        assert refusals == [(bridge_protocol.ERR_MASS_REMOVAL_REFUSED,
                             f"{bridge_protocol.ERR_MASS_REMOVAL_REFUSED} details")]
        errors = logged(mock_logger, "error")
        assert bridge_protocol.ERR_MASS_REMOVAL_REFUSED in errors
        assert "allow-list" in errors, "the log must carry the remedy, not just the code"

    def test_version_mismatch_on_the_attach_also_halts(self, mock_logger):
        # Distinct from the hello-frame skew: the node accepted the connection
        # and rejected the attach args. Same conclusion, different route in.
        state = self._refuse(mock_logger, bridge_protocol.ERR_VERSION_MISMATCH)
        assert state["client"].halted
        assert state["client"].halted_reason == bridge_protocol.ERR_VERSION_MISMATCH
        assert state["delays"] == []
        said = logged(mock_logger, "error")
        assert "Install/update the Matter bridge" in said
        # States the REQUIREMENT, not a guarantee about what the menu installs:
        # the pinned bridge-node version is bumped by the release commit AFTER
        # this PR, so until then the menu installs a node that is still v1.
        assert "needs the paired bridge-node release" in said
        assert "installs the exact node version" not in said

    def test_a_transient_refusal_reconnects_and_names_the_code(self, mock_logger):
        # `internal` says the node fell over on its own; that genuinely may work
        # next time. What must not survive is the bare traceback it used to log.
        state = self._refuse(mock_logger, bridge_protocol.ERR_INTERNAL)
        assert not state["client"].halted
        assert state["delays"], "a transient refusal must be retried"
        warnings = logged(mock_logger, "warning")
        assert bridge_protocol.ERR_INTERNAL in warnings
        assert "handshake failed" in warnings
        assert not mock_logger.exception.called, "a known error_code is not a traceback"

    def test_malformed_args_is_treated_as_transient(self, mock_logger):
        state = self._refuse(mock_logger, bridge_protocol.ERR_MALFORMED_ARGS)
        assert not state["client"].halted
        assert state["delays"]


class TestEndpointMapInvalid:
    """§1.1 — the one refusal where dropping the socket destroys the way out.

    In this state the node serves nothing and accepts exactly ``get_status``,
    ``get_pairing`` and ``rebuild_endpoint_map``. That rebuild is PRD §7's
    user-confirmed recovery, so the connection is held open, un-attached.
    """

    def _recovering(self, mock_logger, overrides=None):
        table = {bridge_protocol.CMD_ATTACH: error_response(
            bridge_protocol.ERR_ENDPOINT_MAP_INVALID,
            EXCHANGES["endpoint_map_invalid"]["response"]["details"])}
        table.update(overrides or {})
        fake = _fake(responder=golden_responder(table))
        return fake, _client(mock_logger, fake)

    def test_the_connection_is_kept_open_un_attached(self, mock_logger):
        async def scenario():
            refusals = []
            fake, client = self._recovering(mock_logger)
            client._on_attach_refused = lambda code, details: refusals.append(code)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            assert client.connected, "the recovery commands need this socket"
            assert not client.attached
            assert client.recovery
            assert not client.halted
            assert refusals == [bridge_protocol.ERR_ENDPOINT_MAP_INVALID]
            assert "confirm the rebuild" in logged(mock_logger, "error")
            assert "renumbers nothing" in logged(mock_logger, "error")

            await client.close()
            task.cancel()
        run(scenario())

    def test_the_three_recovery_commands_still_work(self, mock_logger):
        # §1.1 names exactly these three. If the client cannot reach them, the
        # refuse-to-start state is a dead end rather than a recoverable one.
        async def scenario():
            fake, client = self._recovering(mock_logger)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            assert (await client.get_status()).endpoint_count == 2
            assert (await client.get_pairing()).commissioned is True

            await client.close()
            task.cancel()
        run(scenario())

    def test_a_successful_rebuild_re_attaches(self, mock_logger):
        # The map is valid again, so the connection stops being a three-command
        # lifeline: without this the export stays dark until the next reconnect.
        async def scenario():
            attached = []
            # Once the map is rebuilt the node accepts the attach it refused.
            answers = {bridge_protocol.CMD_ATTACH: error_response(
                bridge_protocol.ERR_ENDPOINT_MAP_INVALID, "map unreadable")}

            def responder(frame):
                command = frame["command"]
                if command == bridge_protocol.CMD_REBUILD_ENDPOINT_MAP:
                    answers[bridge_protocol.CMD_ATTACH] = FRAMES["attach"]["response"]
                body = {**RESPONSES, **answers}.get(command)
                return [{**body, "message_id": frame["message_id"]}]

            fake = _fake(responder=responder)
            client = _client(mock_logger, fake, on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)
            assert not client.attached

            status = await client.rebuild_endpoint_map()

            assert client.attached, "the client must re-attach once the map is rebuilt"
            assert not client.recovery
            assert attached and attached[-1] is status
            assert bridge_protocol.CMD_ATTACH in fake.sent_commands()

            await client.close()
            task.cancel()
        run(scenario())

    def test_an_unreadable_IDENTITY_is_not_offered_the_rebuild_remedy(self, mock_logger):
        """⊗ One error code, two opposite remedies (§1.1).

        `endpoint_map_invalid` covers every refuse-to-start reason, so the
        reason text is the only thing on the wire that distinguishes them. The
        map remedy tells the user to confirm a §3.11 rebuild — which the node
        refuses outright for an unreadable identity, because clearing that
        refusal would serve endpoints under a serial no ecosystem has seen. So
        it is not merely unhelpful here; it points at the one door deliberately
        locked against this fault.
        """
        async def scenario():
            fake, client = self._recovering(mock_logger, overrides={
                bridge_protocol.CMD_ATTACH: error_response(
                    bridge_protocol.ERR_ENDPOINT_MAP_INVALID,
                    f"{bridge_protocol.REFUSE_IDENTITY_UNREADABLE}; only get_status...")})
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            errors = logged(mock_logger, "error")
            assert "identity file is unreadable" in errors
            assert "CANNOT fix this" in errors
            assert "confirm the rebuild" not in errors
            assert "renumbers nothing" not in errors

            await client.close()
            task.cancel()
        run(scenario())

    def test_the_post_rebuild_re_attach_CARRIES_the_outstanding_intent(self, mock_logger):
        """⊗ A node that was refusing never took our un-export either.

        Only `client.attach()` with no arguments was pinned, so dropping the
        intent survived — and the very first thing the rebuilt node would then
        see is an attach that empties its live set with no §3.1 opt-in, which
        it refuses with `mass_removal_refused`. That refusal HALTS, so the
        rebuild the user had just confirmed ends in a permanently dead client
        behind a message blaming an allow-list that was never the problem.
        """
        async def scenario():
            answers = {bridge_protocol.CMD_ATTACH: error_response(
                bridge_protocol.ERR_ENDPOINT_MAP_INVALID, "map unreadable")}
            sent_intents: list = []

            def responder(frame):
                command = frame["command"]
                if command == bridge_protocol.CMD_REBUILD_ENDPOINT_MAP:
                    answers[bridge_protocol.CMD_ATTACH] = FRAMES["attach"]["response"]
                if command == bridge_protocol.CMD_ATTACH:
                    sent_intents.append(frame["args"].get(bridge_protocol.ARG_INTENT))
                body = {**RESPONSES, **answers}.get(command)
                return [{**body, "message_id": frame["message_id"]}]

            fake = _fake(responder=responder)
            client = _client(mock_logger, fake, replace_all_provider=lambda: 7)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            await client.rebuild_endpoint_map()

            assert sent_intents[-1] == bridge_protocol.INTENT_REPLACE_ALL, (
                "the re-attach must carry the debt the refusal never discharged")
            await client.close()
            task.cancel()
        run(scenario())

    def test_a_rebuild_whose_re_attach_FAILS_is_still_a_completed_rebuild(self, mock_logger):
        """⊗ The node writes the map and stops refusing BEFORE it answers us.

        Letting a re-attach failure after that propagate made the menu report
        "the bridge node is unchanged and still refusing to export" — both
        clauses false — leave `recovery` set so every state push went on being
        dropped, and invite the user to repeat an operation that had already
        discarded the persisted baseline.
        """
        async def scenario():
            answers = {bridge_protocol.CMD_ATTACH: error_response(
                bridge_protocol.ERR_ENDPOINT_MAP_INVALID, "map unreadable")}

            def responder(frame):
                command = frame["command"]
                if command == bridge_protocol.CMD_REBUILD_ENDPOINT_MAP:
                    # The rebuild worked; the re-attach after it does not.
                    answers[bridge_protocol.CMD_ATTACH] = error_response(
                        bridge_protocol.ERR_INTERNAL, "node is busy")
                body = {**RESPONSES, **answers}.get(command)
                return [{**body, "message_id": frame["message_id"]}]

            fake = _fake(responder=responder)
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            status = await client.rebuild_endpoint_map()

            assert status is not None, "the rebuild's own report, not an exception"
            assert not client.recovery, (
                "the node has stopped refusing; leaving this set drops every push")
            assert not client.attached
            assert "re-attaching was refused" in logged(mock_logger, "warning")
            await client.close()
            task.cancel()
        run(scenario())

    def test_state_pushes_are_dropped_while_un_attached(self, mock_logger):
        # `connected` is true here, so a transport-level check would have posted
        # state into a node that is serving no endpoints at all.
        async def scenario():
            fake, client = self._recovering(mock_logger)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.recovery)

            await client.set_state(123456789, {"onOff": True})
            assert bridge_protocol.CMD_SET_STATE not in fake.sent_commands()

            await client.close()
            task.cancel()
        run(scenario())


class TestSetStateFailurePaths:
    """§3.4 — a push must never raise on Indigo's device thread, and must never lie."""

    def test_a_send_that_raises_is_dropped_not_propagated(self, mock_logger):
        # The listen loop has not noticed the socket died, so `connected` is
        # still True and the guard passes — then send() raises straight into
        # whatever Indigo callback triggered the state change.
        class DyingSocket(FakeWebSocket):
            async def send(self, raw: str) -> None:
                import json as _json
                if _json.loads(raw).get("command") == bridge_protocol.CMD_SET_STATE:
                    raise ConnectionResetError("broken pipe")
                await super().send(raw)

        async def scenario():
            fake = DyingSocket(responder=golden_responder(), handshake=HELLO)
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            mock_logger.debug.reset_mock()

            await client.set_state(123456789, {"onOff": True})   # must not raise

            assert "send failed" in logged(mock_logger, "debug")
            assert "123456789" in logged(mock_logger, "debug")

            await client.close()
            task.cancel()
        run(scenario())

    def test_a_push_while_halted_warns_that_nothing_is_being_delivered(self, mock_logger):
        # "attach will reconcile" is true while reconnecting and false while
        # halted — there is no reconnect coming. Logging it at debug meant the
        # one state where the export is silently dead was the quietest of all.
        async def scenario():
            client = _client(mock_logger, _fake())
            client.halted = True
            client.halted_reason = "version_skew"

            await client.set_state(123456789, {"onOff": True})

            warnings = logged(mock_logger, "warning")
            assert "halted" in warnings
            assert "NOT being delivered" in warnings
            assert "version_skew" in warnings
        run(scenario())

    def test_an_unmatched_error_names_the_device(self, mock_logger):
        # §3.4 responses are not awaited, so the warning is all anyone gets. A
        # bare message_id is not something a user can act on.
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_SET_STATE: EXCHANGES["set_state_unknown_device"]["response"]}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)

            await client.set_state(123456791, {"onOff": True})
            await settle(lambda: mock_logger.warning.called)

            warnings = logged(mock_logger, "warning")
            assert "set_state dev 123456791" in warnings, warnings
            assert bridge_protocol.ERR_UNKNOWN_DEVICE in warnings
            # Matched or logged, the note is consumed either way.
            assert client._send_context == {}

            await client.close()
            task.cancel()
        run(scenario())


class TestHandshakeInterleaving:
    """The attach is pumped inline — everything else on the wire must survive it."""

    def test_an_event_arriving_during_the_handshake_is_not_lost(self, mock_logger):
        # The node may emit before it answers: it has an attached client the
        # instant it processes the attach. The inline pump has to dispatch those
        # normally, which means on_command CAN fire before on_attached.
        async def scenario():
            order = []

            def responder(frame):
                if frame["command"] != bridge_protocol.CMD_ATTACH:
                    return golden_responder()(frame)
                return [
                    {"event": bridge_protocol.EVT_COMMAND,
                     "data": FRAMES["command_on_off"]["data"]},
                    {**FRAMES["attach"]["response"], "message_id": frame["message_id"]},
                ]

            fake = _fake(responder=responder)
            client = _client(mock_logger, fake,
                             on_command=lambda cmd: order.append(("command", cmd.command)),
                             on_attached=lambda _s, _i=False: order.append(("attached", None)))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: len(order) == 2)

            assert order == [("command", "onOff"), ("attached", None)], order
            assert client.attached
            assert client.last_event_ts is not None

            await client.close()
            task.cancel()
        run(scenario())


class TestHaltAndResume:
    """The full skew → halt → fix → resume → attach cycle, behaviourally."""

    def test_a_resumed_client_attaches_to_a_fixed_node(self, mock_logger):
        async def scenario():
            sockets = [_fake(handshake=SKEWED_HELLO), _fake()]
            index = {"i": 0}

            def connect(_uri):
                i = min(index["i"], len(sockets) - 1)
                index["i"] += 1
                return returns(sockets[i])

            async def fake_sleep(_delay):
                await asyncio.sleep(0)

            attached = []
            client = _client(mock_logger, sockets[0], connect=connect, sleep=fake_sleep,
                             on_attached=lambda status, _intent=False: attached.append(status))

            await asyncio.wait_for(client.run(), timeout=2)
            assert client.halted and client.halted_reason == "version_skew"
            assert not attached

            client.resume()                       # the agent was restarted
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)

            assert client.attached
            assert attached, "the fixed node must actually be attached to"
            assert bridge_protocol.CMD_ATTACH in sockets[1].sent_commands()

            await client.close()
            task.cancel()
        run(scenario())


class TestReattach:
    """§3.1 on a live connection is a refresh, not just a frame on the wire."""

    def test_attach_on_a_live_connection_updates_the_status(self, mock_logger):
        async def scenario():
            answers = {bridge_protocol.CMD_ATTACH: FRAMES["attach"]["response"]}

            def responder(frame):
                body = {**RESPONSES, **answers}.get(frame["command"])
                return [{**body, "message_id": frame["message_id"]}]

            fake = _fake(responder=responder)
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            assert client.status.endpoint_count == 0

            # The node now serves the two-endpoint set.
            answers[bridge_protocol.CMD_ATTACH] = EXCHANGES["attach_with_endpoints"]["response"]
            refreshed = await client.attach([KITCHEN_LAMP])

            assert client.status is refreshed
            assert refreshed.endpoint_count == 2
            assert [ep.endpoint_number for ep in client.status.endpoints] == [2, 3]

            await client.close()
            task.cancel()
        run(scenario())


class TestEventDiagnostics:
    """§5 — a callback that blows up must say WHICH event blew it up."""

    def test_the_failure_log_names_the_event_and_its_data(self, mock_logger):
        def boom(_command):
            raise RuntimeError("handler exploded")

        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake, on_command=boom)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await fake.push_event(bridge_protocol.EVT_COMMAND, FRAMES["command_on_off"]["data"])
            await settle(lambda: mock_logger.exception.called)

            reported = logged(mock_logger, "exception")
            assert bridge_protocol.EVT_COMMAND in reported
            assert "123456789" in reported, "the payload is the lead; log it"
            assert client.connected

            await client.close()
            task.cancel()
        run(scenario())


class TestResultValidation:
    """A missing field in a result is a protocol error, never a plausible default."""

    def test_upsert_endpoint_without_an_endpoint_number_raises(self, mock_logger):
        # Endpoint numbers ARE the exported accessory's identity (§6.3). A
        # defaulted 0 would be fed straight to the drift detector that exists to
        # catch exactly this kind of divergence.
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_UPSERT_ENDPOINT: {"result": {}}}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            with pytest.raises(bridge_protocol.BridgeProtocolError):
                await client.upsert_endpoint(KITCHEN_LAMP)

            await client.close()
            task.cancel()
        run(scenario())

    def test_a_window_without_pairing_codes_raises(self, mock_logger):
        # An empty code is handed to the user as the thing to type into their
        # ecosystem. A window that opened with no usable code is worse than one
        # that failed to open.
        async def scenario():
            fake = _fake(responder=golden_responder(
                {bridge_protocol.CMD_OPEN_WINDOW:
                    {"result": {"windowExpiresAt": "2026-08-04T12:15:00.000Z"}}}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)

            with pytest.raises(bridge_protocol.BridgeProtocolError) as excinfo:
                await client.open_commissioning_window()
            assert "manualPairingCode" in str(excinfo.value)

            await client.close()
            task.cancel()
        run(scenario())


class TestHandshakeReplaceAll:
    """E5/XAC7: the handshake attach can carry §3.1's opt-in, on request.

    An un-export that never landed leaves the node holding accessories nobody
    will ever ask it to remove again — the allow-list is empty, so XG5 says no
    client, so there is no attach. ``export_bridge`` reconnects on purpose for
    exactly that, and the attach it makes has to carry the intent or the node
    answers ``mass_removal_refused`` every time.
    """

    def test_an_empty_set_carries_the_intent_when_the_provider_says_so(self, mock_logger):
        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: True,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            frame = sent(fake, bridge_protocol.CMD_ATTACH)
            assert frame["args"][bridge_protocol.ARG_INTENT] == bridge_protocol.INTENT_REPLACE_ALL
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_a_debt_carries_the_intent_even_beside_a_DISJOINT_re_add(self, mock_logger):
        """⊗ The permanent halt. The desired set's size must not gate the intent.

        The old rule was "only ask the provider when we are sending nothing",
        on the reasoning that a `replace_all` beside real endpoints is
        meaningless. It is not meaningless — it is the difference between
        recovering and halting forever. Empty the allow-list while the node is
        down (debt = 5), then export a *different* device: the attach carries
        one endpoint, so the intent was withheld, but the node's §3.1 guard
        still saw five removals against zero survivors, refused with
        `mass_removal_refused` — which HALTS — and told the user to go and check
        an allow-list that was never the problem. Nothing retries a halt.

        Carrying it is safe in the only direction that matters: §3.1's guard
        fires solely when the reconcile would leave the live set EMPTY, so on an
        attach carrying real endpoints the flag licenses nothing the desired set
        was not already asking for.
        """
        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [KITCHEN_LAMP],
                             replace_all_provider=lambda: 5,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            args = sent(fake, bridge_protocol.CMD_ATTACH)["args"]
            assert args[bridge_protocol.ARG_INTENT] == bridge_protocol.INTENT_REPLACE_ALL
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_no_debt_means_no_intent_however_big_the_set(self, mock_logger):
        """The flag is still a debt receipt, not a standing licence."""
        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [KITCHEN_LAMP],
                             replace_all_provider=lambda: 0,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            assert bridge_protocol.ARG_INTENT not in sent(fake, bridge_protocol.CMD_ATTACH)["args"]
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_a_raising_provider_attaches_without_the_intent(self, mock_logger):
        """Fail safe: the destructive reading of a broken flag is the wrong one."""
        def _boom():
            raise RuntimeError("prefs are unreadable")

        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=_boom,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            assert bridge_protocol.ARG_INTENT not in sent(fake, bridge_protocol.CMD_ATTACH)["args"]
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_the_default_is_no_intent(self, mock_logger):
        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake, endpoint_provider=lambda: [],
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            assert bridge_protocol.ARG_INTENT not in sent(fake, bridge_protocol.CMD_ATTACH)["args"]
            await client.close()
            task.cancel()

        asyncio.run(scenario())


def _refuse_first_attach(error_code: str, details: str):
    """Answer the FIRST attach with ``error_code``, then behave normally."""
    base = golden_responder()
    seen: list = []

    def _respond(frame: dict) -> list:
        if frame["command"] == bridge_protocol.CMD_ATTACH and not seen:
            seen.append(1)
            return [{"message_id": frame["message_id"],
                     "error_code": error_code, "details": details}]
        return base(frame)

    return _respond


class TestMassRemovalBeltAndBraces:
    """`mass_removal_refused` HALTS, and a halted client retries nothing.

    Reaching it while an un-export is genuinely outstanding strands every
    exported accessory in every ecosystem permanently, behind a message telling
    the user to check an allow-list that was never the problem.
    """

    def test_a_refusal_with_a_debt_recorded_retries_once_with_the_intent(self, mock_logger):
        """The belt behind `_replace_all`'s braces.

        A debt normally carries the intent outright, so this fires only when the
        first read of the flag did not see one — a prefs read that glitched, or
        a debt written between the two. That is exactly when halting would be
        unrecoverable, because a halted client retries nothing ever again.
        """
        reads: list = []

        def _flaky_provider():
            reads.append(1)
            if len(reads) == 1:
                raise RuntimeError("prefs are momentarily unreadable")
            return 5

        async def scenario():
            attached = []
            fake = _fake(responder=_refuse_first_attach(
                bridge_protocol.ERR_MASS_REMOVAL_REFUSED,
                "attach would remove all 5 live endpoints"))
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=_flaky_provider,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)

            assert client.attached, "a debt-backed refusal must not halt the client"
            assert not client.halted
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert len(attaches) == 2, "exactly one retry, not a loop"
            assert bridge_protocol.ARG_INTENT not in attaches[0]["args"]
            assert attaches[1]["args"][bridge_protocol.ARG_INTENT] == \
                bridge_protocol.INTENT_REPLACE_ALL
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_a_refusal_with_NO_debt_still_halts(self, mock_logger):
        """The §3.1 guard must not become a speed bump.

        A client that was never told to un-export anything has no business
        retrying its way past a refusal that exists to stop exactly that.
        """
        async def scenario():
            fake = _fake(responder=_refuse_first_attach(
                bridge_protocol.ERR_MASS_REMOVAL_REFUSED,
                "attach would remove all 5 live endpoints"))
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: 0)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.halted)
            assert client.halted
            assert client.halted_reason == bridge_protocol.ERR_MASS_REMOVAL_REFUSED
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert len(attaches) == 1, "no debt, no retry"
            await client.close()
            task.cancel()

        asyncio.run(scenario())


def _guarding_node():
    """A node that enforces §3.1 against a NON-empty live set, as #141 made it.

    The restore means the node comes up holding the last-known endpoint set, so
    an emptying attach meets an armed guard on the very first try — which before
    the restore it never did, because nothing existed until the plugin attached.
    """
    base = golden_responder()

    def _respond(frame: dict) -> list:
        if frame["command"] == bridge_protocol.CMD_ATTACH:
            args = frame.get("args") or {}
            empties = not args.get("endpoints")
            no_intent = args.get(bridge_protocol.ARG_INTENT) != bridge_protocol.INTENT_REPLACE_ALL
            if empties and no_intent:
                return [{"message_id": frame["message_id"],
                         "error_code": bridge_protocol.ERR_MASS_REMOVAL_REFUSED,
                         "details": "attach would remove all 4 live endpoints"}]
        return base(frame)

    return _respond


class TestAllowListThatClassifiesToNothing:
    """A non-empty export list that yields NO specs (issue #141 follow-up).

    Every entry is re-classified on every attach, and each is skipped if its
    Indigo device was deleted, stopped being exportable, lost its declared role,
    or raised out of `states_for`. A one-device allow-list whose device the user
    deleted does it unaided.

    That combination was unreachable before the startup restore: with nothing
    created until the plugin attached, the node's live set was empty, §3.1's
    guard was never armed, and the empty attach was a harmless no-op. The node
    now restores its last-known set BEFORE going online, so the same routine
    restart sends `[]` into an armed guard — and `mass_removal_refused` HALTS.
    """

    def test_does_not_halt_when_the_classifier_empties_a_non_empty_list(self, mock_logger):
        """⊗ Before the fix this halted the client permanently, every reload.

        Drop `export_count_provider` (or stop passing `specs` to `_replace_all`)
        and the attach goes out bare, the node refuses, `mass_removal_refused` is
        in the halting set, and the user is told to check an export list that has
        entries in it and is not the problem.
        """
        async def scenario():
            attached = []
            fake = _fake(responder=_guarding_node())
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: 0,
                             export_count_provider=lambda: 3,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached or client.halted)

            assert not client.halted, "an unbridgeable allow-list must never be terminal"
            assert client.attached
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert len(attaches) == 1, "the intent goes out first time, not after a refusal"
            assert attaches[0]["args"][bridge_protocol.ARG_INTENT] == \
                bridge_protocol.INTENT_REPLACE_ALL
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_says_so_loudly_rather_than_removing_everything_quietly(self, mock_logger):
        """"Everything you exported is unbridgeable" is not a debug-level fact."""
        async def scenario():
            attached = []
            fake = _fake(responder=_guarding_node())
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: 0,
                             export_count_provider=lambda: 3,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            await client.close()
            task.cancel()

        asyncio.run(scenario())
        warned = " ".join(str(call) for call in mock_logger.warning.call_args_list)
        assert "NONE of them can be bridged" in warned
        assert "endpoint numbers are kept" in warned, "and that it is recoverable"

    def test_a_genuinely_empty_allow_list_still_carries_no_intent(self, mock_logger):
        """⊗ The guard rail. The §3.1 opt-in must keep its teeth.

        Nothing declared means nothing was asked for, and XG5 means the client
        should not even exist. Returning the intent unconditionally on an empty
        desired set would hand every stale plugin instance a standing licence to
        un-export the lot — which is the exact thing §3.1 exists to refuse.
        """
        async def scenario():
            fake = _fake(responder=_guarding_node())
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: 0,
                             export_count_provider=lambda: 0)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.halted)

            assert client.halted, "the guard still refuses, and refusing still halts"
            assert client.halted_reason == bridge_protocol.ERR_MASS_REMOVAL_REFUSED
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert bridge_protocol.ARG_INTENT not in attaches[0]["args"]
            await client.close()
            task.cancel()

        asyncio.run(scenario())

    def test_a_declared_count_that_cannot_be_read_does_not_invent_a_licence(self, mock_logger):
        """A provider that raises must fail towards the guard, not past it."""
        def _broken():
            raise RuntimeError("the store is locked")

        async def scenario():
            fake = _fake(responder=_guarding_node())
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: [],
                             replace_all_provider=lambda: 0,
                             export_count_provider=_broken)
            task = asyncio.create_task(client.run())
            await settle(lambda: client.halted)

            assert client.halted
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert bridge_protocol.ARG_INTENT not in attaches[0]["args"]
            await client.close()
            task.cancel()

        asyncio.run(scenario())


class TestAttachDeadlineSizing:
    """The discharge attach sends nothing and removes everything.

    `attach_timeout_for(len(specs))` on an empty set is the 8s floor, while the
    node is paced at ~100ms per removal (§3.3) — so ~80 exports timed out
    mid-reconcile, the socket was torn down, and the retry did the same thing
    forever. The accessories never left.
    """

    def _sizes(self, mock_logger, monkeypatch, specs, owed):
        counts: list = []
        real = bridge_client.attach_timeout_for
        monkeypatch.setattr(bridge_client, "attach_timeout_for",
                            lambda n: counts.append(n) or real(n))

        async def scenario():
            attached = []
            fake = _fake()
            client = _client(mock_logger, fake,
                             endpoint_provider=lambda: specs,
                             replace_all_provider=lambda: owed,
                             on_attached=lambda status, _intent=False: attached.append(status))
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await settle(lambda: attached)
            await client.close()
            task.cancel()

        asyncio.run(scenario())
        return counts

    def test_the_deadline_is_sized_from_the_DEBT_when_nothing_is_sent(
            self, mock_logger, monkeypatch):
        counts = self._sizes(mock_logger, monkeypatch, [], 80)
        assert 80 in counts, f"the discharge attach was sized from {counts}"
        assert bridge_client.attach_timeout_for(80) > bridge_client.ATTACH_TIMEOUT, \
            "80 removals must exceed the flat floor, or this proves nothing"

    def test_the_larger_of_the_two_counts_wins(self, mock_logger, monkeypatch):
        counts = self._sizes(mock_logger, monkeypatch, [KITCHEN_LAMP], 0)
        assert counts == [1]


class TestLockCommandResults:
    """#426 / ADR-0023, plugin side of the wire: the attach flag, the connection identity, and the
    two requests that answer a lock command. Golden frames: BRIDGE_PROTOCOL §3.1, §3.12, §3.13."""

    def test_the_handshake_attach_carries_command_results(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            assert sent(fake, bridge_protocol.CMD_ATTACH)["args"]["commandResults"] is True
            await client.close()
            task.cancel()
        run(scenario())

    def test_a_re_attach_on_a_live_socket_carries_it_too(self, mock_logger):
        """The flag belongs to the socket, so every attach must restate it."""
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            await client.attach([KITCHEN_LAMP])
            attaches = [f for f in fake.sent if f.get("command") == bridge_protocol.CMD_ATTACH]
            assert len(attaches) == 2
            assert all(f["args"]["commandResults"] is True for f in attaches)
            await client.close()
            task.cancel()
        run(scenario())

    def test_the_attach_after_a_reconnect_carries_it(self, mock_logger):
        async def scenario():
            fakes = [_fake(), _fake()]
            index = {"i": 0}

            def connect(_uri):
                i = index["i"]
                index["i"] += 1
                return returns(fakes[min(i, 1)])

            async def fake_sleep(_delay):
                await asyncio.sleep(0)

            client = _client(mock_logger, fakes[0], connect=connect, sleep=fake_sleep)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await fakes[0].close()
            await settle(lambda: bridge_protocol.CMD_ATTACH in fakes[1].sent_commands())
            assert sent(fakes[1], bridge_protocol.CMD_ATTACH)["args"]["commandResults"] is True
            await client.close()
            task.cancel()
        run(scenario())

    def test_a_command_id_is_parsed_and_absent_means_none(self):
        with_id = bridge_protocol.parse_command(FRAMES["command_lock_with_command_id"]["data"])
        without = bridge_protocol.parse_command(FRAMES["command_lock"]["data"])
        assert with_id.command_id == "3f9a1c2b7d4e5a60-1"
        assert without.command_id is None

    @pytest.mark.parametrize("bad", ["", 7, ["x"], {"a": 1}])
    def test_an_unusable_command_id_is_not_read_as_absent(self, bad):
        """Absent would dispatch a command the node is waiting on, with no permission asked."""
        data = {**FRAMES["command_lock"]["data"], "commandId": bad}
        with pytest.raises(ValueError):
            bridge_protocol.parse_command(data)

    def test_a_null_command_id_is_absent(self):
        data = {**FRAMES["command_lock"]["data"], "commandId": None}
        assert bridge_protocol.parse_command(data).command_id is None

    def test_an_unparseable_command_is_logged_and_not_delivered(self, mock_logger):
        received = []

        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake, on_command=received.append)
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            await fake.push_event("command", {**FRAMES["command_lock"]["data"], "commandId": 5})
            await settle(lambda: mock_logger.exception.called)
            assert client.connected
            await client.close()
            task.cancel()
        run(scenario())
        assert received == []
        assert mock_logger.exception.called

    def test_each_connection_gets_a_new_identity_and_commands_are_stamped_with_it(self, mock_logger):
        received = []

        async def scenario():
            fakes = [_fake(), _fake()]
            index = {"i": 0}

            def connect(_uri):
                i = index["i"]
                index["i"] += 1
                return returns(fakes[min(i, 1)])

            async def fake_sleep(_delay):
                await asyncio.sleep(0)

            client = _client(mock_logger, fakes[0], connect=connect, sleep=fake_sleep,
                             on_command=received.append)
            assert client.connection_id == 0
            task = asyncio.create_task(client.run())
            await client.wait_connected(timeout=2)
            first = client.connection_id
            await fakes[0].push_event("command", FRAMES["command_lock_with_command_id"]["data"])
            await settle(lambda: received)
            await fakes[0].close()
            await settle(lambda: client.connection_id != first)
            await client.wait_connected(timeout=2)
            await fakes[1].push_event("command", FRAMES["command_lock_with_command_id"]["data"])
            await settle(lambda: len(received) == 2)
            assert first >= 1 and client.connection_id == first + 1
            assert [c.connection_id for c in received] == [first, first + 1]
            await client.close()
            task.cancel()
        run(scenario())

    def test_connection_ids_are_unique_across_client_objects(self, mock_logger):
        """A command stamped by a replaced client must never match the new client's id."""
        async def scenario():
            ids = []
            for _ in range(2):
                fake = _fake()
                client = _client(mock_logger, fake)
                assert client.connection_id == 0
                task = asyncio.create_task(client.run())
                await client.wait_connected(timeout=2)
                ids.append(client.connection_id)
                await client.close()
                task.cancel()
            assert ids[0] >= 1 and ids[1] >= 1 and ids[0] != ids[1]
        run(scenario())

    def test_command_begin_sends_the_golden_frame_and_reads_accepted(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            assert await client.command_begin("3f9a1c2b7d4e5a60-1", client.connection_id) is True
            frame = sent(fake, bridge_protocol.CMD_COMMAND_BEGIN)
            assert frame["args"] == EXCHANGES["command_begin_accepted"]["request"]["args"]
            await client.close()
            task.cancel()
        run(scenario())

    def test_only_accepted_true_is_a_yes(self, mock_logger):
        """`false`, a missing key, a truthy non-bool and no result at all are all refusals."""
        async def scenario():
            for body, expected in ((EXCHANGES["command_begin_refused"]["response"], False),
                                   ({"message_id": "x", "result": {}}, False),
                                   ({"message_id": "x", "result": {"accepted": "yes"}}, False),
                                   ({"message_id": "x", "result": None}, False)):
                fake = _fake(responder=golden_responder({bridge_protocol.CMD_COMMAND_BEGIN: body}))
                client = _client(mock_logger, fake)
                task = asyncio.create_task(client.run())
                await client.wait_attached(timeout=2)
                assert await client.command_begin("id-1", client.connection_id) is expected
                await client.close()
                task.cancel()
        run(scenario())

    def test_an_error_response_to_command_begin_raises(self, mock_logger):
        async def scenario():
            error = {"message_id": "x", "error_code": bridge_protocol.ERR_NOT_ATTACHED,
                     "details": "superseded"}
            fake = _fake(responder=golden_responder({bridge_protocol.CMD_COMMAND_BEGIN: error}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            with pytest.raises(bridge_protocol.BridgeProtocolError):
                await client.command_begin("id-1", client.connection_id)
            await client.close()
            task.cancel()
        run(scenario())

    def test_a_command_from_an_earlier_connection_sends_no_command_begin(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            with pytest.raises(bridge_client.StaleConnection):
                await client.command_begin("id-1", client.connection_id - 1)
            assert bridge_protocol.CMD_COMMAND_BEGIN not in fake.sent_commands()
            await client.close()
            task.cancel()
        run(scenario())

    def test_command_begin_on_a_closed_client_is_stale_not_sent(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            connection = client.connection_id
            await client.close()
            with pytest.raises(bridge_client.StaleConnection):
                await client.command_begin("id-1", connection)
            assert bridge_protocol.CMD_COMMAND_BEGIN not in fake.sent_commands()
            task.cancel()
        run(scenario())

    def test_command_result_sends_the_golden_frames(self, mock_logger):
        async def scenario():
            fake = _fake()
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            assert await client.command_result("3f9a1c2b7d4e5a60-1", True) is True
            assert sent(fake, bridge_protocol.CMD_COMMAND_RESULT)["args"] == \
                EXCHANGES["command_result_accepted"]["request"]["args"]
            await client.command_result("3f9a1c2b7d4e5a60-1", False, "device not found")
            assert sent(fake, bridge_protocol.CMD_COMMAND_RESULT)["args"] == \
                EXCHANGES["command_result_failure_accepted"]["request"]["args"]
            await client.close()
            task.cancel()
        run(scenario())

    def test_command_result_never_raises_and_says_false_when_not_wanted(self, mock_logger):
        async def scenario():
            refused = EXCHANGES["command_result_refused"]["response"]
            fake = _fake(responder=golden_responder({bridge_protocol.CMD_COMMAND_RESULT: refused}))
            client = _client(mock_logger, fake)
            task = asyncio.create_task(client.run())
            await client.wait_attached(timeout=2)
            assert await client.command_result("id-1", True) is False       # node: not wanted
            await fake.close()                                              # socket gone
            assert await client.command_result("id-1", True) is False       # must not raise
            await client.close()
            task.cancel()
        run(scenario())
