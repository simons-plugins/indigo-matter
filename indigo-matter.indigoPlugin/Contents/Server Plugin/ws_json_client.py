"""Reconnecting JSON-over-WebSocket client core — shared transport for both peers.

The plugin talks to two Node processes over the same envelope grammar:

* **matter-server** (inbound controller) — :mod:`matter_client`
* **the bridge node** (outbound export) — :mod:`bridge_client`, BRIDGE_PROTOCOL.md

Everything they share lives here: the run loop (connect → listen → reconnect with
``min(2**attempt, 30)`` backoff), ``message_id`` → future correlation with a
``wait_for`` deadline, disconnect handling (in-flight futures fail with
``ConnectionError``; ``on_disconnect`` only on a genuine drop of a live
connection), and the once-per-streak repeated-failure diagnostic.

The failure handling is deliberate and shared for the same reason the happy path
is: a peer that opens the socket and never speaks gets :data:`HELLO_TIMEOUT`
rather than an unbounded wait; a frame that will not decode is dropped with the
frame in the log and the connection kept; every way out of a connection attempt
closes the socket; and a halt latched inside one iteration of the loop wins over
a :meth:`WsJsonClient.resume` racing it from another thread.

What is *not* shared is the handshake: matter-server pushes ``server_info`` and
then wants ``start_listening``, while the bridge node pushes a bare hello frame
and then wants ``attach``. That step is the :meth:`WsJsonClient._handshake` hook.
Frame classification is hooked too, so :mod:`protocol`'s rename firewall stays
intact — this module never names a wire field.

No Indigo dependency; the connection factory is injectable so both clients are
testable against an in-process fake WebSocket (no Node process).
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, NamedTuple, Optional

# Exceptions that mean "the socket dropped, reconnect". websockets raises its own
# WebSocketException family; we also accept the stdlib connection errors so the
# in-process fake can signal a drop without importing websockets internals.
try:  # pragma: no cover - import guard
    import websockets
    from websockets.exceptions import WebSocketException
    WS_ERRORS: tuple = (OSError, ConnectionError, WebSocketException)

    def _default_connect(uri: str) -> Awaitable:
        return websockets.connect(uri, open_timeout=10, ping_interval=20, max_size=MAX_FRAME_BYTES)
except ImportError:  # pragma: no cover
    websockets = None
    WS_ERRORS = (OSError, ConnectionError)

    def _default_connect(uri: str) -> Awaitable:
        raise RuntimeError("websockets library not available")

MAX_BACKOFF = 30.0

#: How long a connection must stay up before it counts as a healthy one and the
#: reconnect backoff and failure streak restart (issue #403). Equal to
#: :data:`MAX_BACKOFF` on purpose: a connection that dies sooner than the longest
#: wait this client ever sleeps is flapping, so a connection has to outlast the
#: worst-case wait to be believed.
#: A drop BEFORE this keeps the backoff growing and counts toward the
#: repeated-failure report; a drop at or after it resets both.
MIN_HEALTHY_UPTIME = 30.0

#: Largest single frame we accept. ``start_listening`` returns every node in ONE
#: frame (about 7.6 KB a node), and the library's 1 MiB default is only ~140
#: nodes — past it the library closes with 1009 and the dump can never arrive
#: (issue #396). 64 MiB is ~8,000 nodes; the buffer is only allocated for a frame
#: that actually is that large, so the headroom costs nothing on a normal home.
MAX_FRAME_BYTES = 64 * 1024 * 1024

#: Close code the library uses when a peer's frame exceeds ``max_size``. Retrying
#: is pointless: the peer will send the same oversized frame again.
CLOSE_MESSAGE_TOO_BIG = 1009

#: How much of a bad frame goes in the log line. Enough to recognise it, not
#: enough to let a peer that is spraying megabytes fill the Indigo event log.
LOG_FRAME_CHARS = 500

#: How many outstanding sends keep a "what was this?" note (H4) — every
#: request that passes a context, whether fire-and-forget or one the caller
#: is still awaiting (#23: the note is what lets a LATE answer to an
#: abandoned wait still be described). Bounded because nothing ever pops the
#: entry for a response the peer never sends.
SEND_CONTEXT_LIMIT = 256


def _truncate(value: Any, limit: int = LOG_FRAME_CHARS) -> str:
    """Render ``value`` for a log line, capped at ``limit`` characters."""
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else f"{text[:limit]}… ({len(text)} chars)"


def pref_str(prefs: dict, key: str, default: str) -> str:
    """Read a string pref, falling back to ``default`` when blank *or* absent.

    ``prefs.get(key, default)`` only fires the default when the key is ABSENT; a
    present-but-empty ``""`` would sail through and yield e.g. ``ws://host:/ws``,
    which websockets then silently connects to on port 80.
    """
    return str(prefs.get(key) or "").strip() or default


class ClientHalted(Exception):
    """Raised by :meth:`WsJsonClient._handshake` (or ``_listen``) to stop reconnecting.

    For failures that reconnecting cannot fix — protocol version skew being the
    one that actually happens (BRIDGE_PROTOCOL §2, skew fails closed) — a retry
    loop is just a spinning error (so is a frame over the size limit, which
    ``_listen`` and ``_connect_once`` halt on). The run loop exits and stays exited
    until :meth:`WsJsonClient.resume_and_run` is called (or :meth:`WsJsonClient.resume`
    plus a new run task).

    ``reason`` is a short machine-readable tag (an error code, ``version_skew``)
    published as :attr:`WsJsonClient.halted_reason` so a supervisor can tell the
    halts apart without parsing the message.
    """

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


class HandshakeFailed(Exception):
    """A handshake failure a reconnect might genuinely fix.

    The counterpart to :class:`ClientHalted`: the run loop logs it plainly (the
    peer told us *why*, so a traceback adds nothing) and retries with the normal
    backoff, counting it toward the repeated-failure diagnostic.
    """


class LateResponse(NamedTuple):
    """A response that arrived after its request's caller stopped waiting.

    Handed to ``on_late_response`` from :meth:`WsJsonClient._log_unmatched` —
    the one place that already has both the send-time ``context`` (if any) and
    the frame's outcome. ``error``/``result`` mirror :meth:`_parse_result`'s two
    shapes: at most one is populated — ``result`` is always ``None`` when
    ``error`` is set, and may itself be a null payload when it isn't. A caller
    with nothing to correlate against (``context`` was never passed, or
    matching this ``message_id`` failed) still gets a note — it is the
    caller's job to decide what an untagged late response means, not this
    transport's.
    """
    message_id: Optional[str]
    context: Any
    error: Optional[tuple]
    result: Any


class WsJsonClient:  # pylint: disable=too-many-instance-attributes
    """A reconnecting WebSocket client that speaks request/response/event JSON."""

    #: Peer name used in log lines; subclasses override.
    PEER = "peer"

    #: Deadline for the peer's bare opening frame. Both peers announce
    #: themselves the instant the socket opens, so anything that does not is not
    #: the peer we think it is — most often something else already on the port.
    #: Without this the first ``recv`` waits forever and the client is wedged in
    #: a state where ``connected`` is False and no reconnect is ever attempted.
    HELLO_TIMEOUT = 5.0

    #: What a connection must show, besides staying up for :data:`MIN_HEALTHY_UPTIME`,
    #: to count as a working one (backoff and failure streak restart when it ends).
    #: ``False`` (default): nothing more — the peer may legitimately stay silent for
    #: hours (the bridge node, held open un-attached in recovery). ``True``: it must
    #: also have delivered a frame after the handshake, for a peer whose handshake
    #: does not wait for its first real answer (see :class:`matter_client.MatterClient`).
    #: Neither is enough alone for a flapping peer: the uptime test is what stops a
    #: server that sends one frame and then dies from resetting the backoff (#403).
    WORKING_NEEDS_FRAME = False

    #: What would let a retry work after a ``frame_too_big`` halt, ending the halt's
    #: message. Per peer, because what grows the oversized frame differs.
    FRAME_TOO_BIG_REMEDY = ""

    # The callbacks ARE the constructor's arity — same trade BridgeClient makes
    # for its own (larger) callback set.
    # pylint: disable=too-many-arguments
    def __init__(
        self,
        uri: str,
        logger: Any,
        *,
        connect: Optional[Callable[[str], Awaitable]] = None,
        on_connect: Optional[Callable[[], Awaitable]] = None,
        on_disconnect: Optional[Callable[[], None]] = None,
        on_repeated_failure: Optional[Callable[[int], None]] = None,
        on_late_response: Optional[Callable[[LateResponse], None]] = None,
        outage_expected: Optional[Callable[[], bool]] = None,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable] = asyncio.sleep,
    ) -> None:
        self.uri = uri
        self.logger = logger
        self._connect = connect or _default_connect
        # on_connect: async, scheduled after each (re)connect — used to re-reconcile.
        # on_disconnect: sync, fired on a real drop (not intentional close) — used to
        # mark devices unreachable. Together they give sleep/wake + crash recovery.
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        # on_repeated_failure: sync, fired ONCE per failure streak (after a couple of
        # consecutive reconnect failures, reset when a healthy connection — see
        # `_was_healthy` — ends) so a
        # supervisor can surface WHY the server is unreachable without log spam.
        self._on_repeated_failure = on_repeated_failure
        # on_late_response: sync, fired from _log_unmatched for a response that
        # missed its own deadline (issue #23) — the transport stays agnostic
        # about what a late answer MEANS; that is the caller's call to make.
        self._on_late_response = on_late_response
        # outage_expected: sync, asked before every RETRYABLE connect-failure log
        # line (a refused connect or a timeout — not a halt, not a handshake the
        # peer answered, not an unexpected teardown) —
        # "did the supervisor take this peer down on purpose?" (issue #340). The
        # window it reports is OWNED by the supervisor, which is the only side
        # that knows it ordered a restart and the only side with the failure
        # branches that must disarm it; this client keeps no copy, so a window
        # the supervisor closes early goes loud again immediately.
        self._outage_expected = outage_expected
        #: Latches the "your outage_expected seam is broken" warning to once per
        #: failure streak. Same shape and the same reason as `_diag_fired`: the
        #: check runs on every connect attempt, so an unlatched warning would
        #: replace the noise #340 removed with noise of its own — but at DEBUG
        #: (where it started) the defect is invisible in Indigo forever, and it
        #: is the only place a broken supervisor is ever mentioned.
        self._outage_check_failed = False
        self._diag_fired = False
        #: Set when the current connection delivered a frame after its handshake.
        #: Set per connection in :meth:`_connect_once` — True from the start for a
        #: client without :attr:`WORKING_NEEDS_FRAME`, which therefore never takes
        #: the frame-too-big halt in :meth:`_listen`.
        self._frame_seen = False
        self._sleep = sleep
        self._now = now

        self._ws = None
        self._pending: dict[str, asyncio.Future] = {}
        # message_id → short human description of the request, covering two
        # cases (P1): (1) written while the caller is still awaiting a
        # response (#23) so a LATE answer can still name the device instead
        # of just an id (H4) — the request only becomes genuinely
        # un-awaited later, if its own wait_for times out (see
        # _request_frame); and (2) a request the caller never awaits at all
        # — e.g. BridgeClient.set_state (§3.4), genuinely fire-and-forget
        # from the moment it's sent. Any object str()-ably describable, not
        # just str — #23's CommissionRequest
        # is the note AND the correlation key a late response is matched against.
        self._send_context: dict[str, Any] = {}
        self._closing = False
        self._running = False
        self._connected_event = asyncio.Event()
        self._reconcile_task: Optional[asyncio.Task] = None
        # Set by retry_now() to cut the backoff wait in _run_loop short; cleared
        # when a wait consumes it (_wait_for_retry) OR on _mark_connected — a
        # poke that lands while already connected has nothing to cut short, and
        # left armed it would silently skip a later, unrelated backoff. The
        # loop this belongs to is captured in run() so retry_now() can wake it
        # from a plain thread (see there).
        self._retry_event = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # liveness flags read by the watchdog (runConcurrentThread)
        self.connected = False
        self.halted = False
        #: Why we halted (``ClientHalted.reason``), or ``None``.
        self.halted_reason: Optional[str] = None
        #: Seconds the connection that just failed had been up, when it connected and
        #: was then dropped before :data:`MIN_HEALTHY_UPTIME` (#403); ``None`` when
        #: the failure was not that kind (a refused connect, a timeout, a handshake
        #: the peer failed). Set before ``on_repeated_failure`` fires, so the hook
        #: can tell "the peer is not there" from "the peer keeps dropping us".
        self.dropped_after: Optional[float] = None
        self.last_event_ts: Optional[float] = None

    # ------------------------------------------------------------------
    # Long-lived run loop
    # ------------------------------------------------------------------
    async def run(self) -> None:
        """Connect → listen → reconnect (backoff) until :meth:`close` or a halt."""
        attempt = 0
        self._running = True
        # Captured so retry_now() — called from a plain thread — has a loop to
        # hand the wake-up to via call_soon_threadsafe.
        self._loop = asyncio.get_running_loop()
        try:
            await self._run_loop(attempt)
        finally:
            self._running = False
            self._loop = None

    async def _run_loop(self, attempt: int) -> None:
        while not self._closing:
            # Latched locally: whether THIS iteration saw a halt. ``self.halted``
            # alone is racy — ``resume`` can clear it from another task while we
            # are awaiting the socket teardown below, which would silently turn a
            # fail-closed halt back into a reconnect loop.
            halted_here = False
            self.dropped_after = None
            try:
                await self._connect_once()
                connected_at = self._now()
                healthy = False
                try:
                    await self._listen()
                finally:
                    # A connection is healthy only once it has STAYED up (#403):
                    # frames alone, or a finished handshake alone, let a peer
                    # that speaks once and dies reconnect at the base delay
                    # forever with the repeated-failure report never firing.
                    healthy = self._note_listen_end(connected_at)
                    if healthy:
                        attempt = 0
                if not healthy and not self._closing:
                    # The peer closed cleanly but too soon: no exception reaches
                    # the handlers below, yet it is still a failed connection — and
                    # without this line it would leave no trace at all (the
                    # repeated-failure hook is None in remote mode).
                    self._report_connect_failure(
                        "%s closed the connection after %.0f s (%s)", self.PEER,
                        self.dropped_after, self.uri)
                    self._maybe_report_repeated_failure(attempt)
            except asyncio.CancelledError:
                raise
            except ClientHalted as exc:
                # Fails closed: no retry, no further frames on this socket.
                self.halted = True
                self.halted_reason = exc.reason or None
                halted_here = True
                self.logger.error("%s halted, not reconnecting: %s", self.PEER, exc)
            except HandshakeFailed as exc:
                # The peer answered and said why; retry, but do not pretend this
                # was a dropped socket and do not dump a traceback for it.
                # NOT routed through _report_connect_failure, and that is the
                # point (#340 review): reaching here means the peer opened the
                # socket and ANSWERED — on the bridge side this exception is
                # raised only after `_handle_attach_refused` has already been
                # notified (bridge_client). A peer that is talking is the
                # opposite of the premise an expected-restart window rests on,
                # and "the node is restarting" is the wrong thing to say over a
                # node that is up and refusing. An update that produced an
                # incompatible node must not be quieter than one that produced
                # no node at all.
                self.logger.warning("%s handshake failed (%s): %s — retrying",
                                    self.PEER, self.uri, exc)
                self._maybe_report_repeated_failure(attempt)
            except asyncio.TimeoutError as exc:
                # Caught BEFORE WS_ERRORS on purpose: from 3.11 asyncio.TimeoutError
                # IS the builtin TimeoutError, which is an OSError — so it would
                # otherwise land in the branch below and log "connection lost: "
                # with an empty reason, the least useful line we could emit.
                self._report_connect_failure("%s timed out (%s): %s", self.PEER, self.uri,
                                             str(exc) or "no detail given")
                self._maybe_report_repeated_failure(attempt)
            except WS_ERRORS as exc:
                self._report_connect_failure(
                    "%s connection lost (%s): %s", self.PEER, self.uri, exc)
                self._maybe_report_repeated_failure(attempt)
            except Exception as exc:  # pylint: disable=broad-except
                # defensive: never let the run loop die
                #
                # Absorbing: everything the connection attempt can raise. The genuine
                # last line of defence — nothing outside _run_loop catches, so an
                # escape here ends reconnection for the life of the process. The
                # finally closes the socket (a leak here once turned the 1s backoff
                # into a connect/attach hammer) and the backoff continues.
                self.logger.exception(
                    "%s (%s): unexpected failure, tearing down the connection: %s",
                    self.PEER, self.uri, exc)
                self._maybe_report_repeated_failure(attempt)
            finally:
                # Every exit from an iteration closes the socket. Leaking it left
                # a half-open connection behind on each cycle — and with the node
                # holding the old socket "attached", the 1s reconnect became a
                # connect/attach hammer.
                await self._close_socket()
                self._mark_disconnected()
            if self._closing or halted_here or self.halted:
                break
            delay = min(2 ** attempt, MAX_BACKOFF)
            attempt += 1
            self.logger.debug("reconnecting to %s in %.0fs", self.PEER, delay)
            if await self._wait_for_retry(delay):
                # Woken by retry_now() rather than timed out: whatever grew this
                # backoff (the node was missing, unreachable, …) just changed, so
                # both this immediate retry and any later failures should start
                # counting from 1s again — the grown delay is stale history.
                attempt = 0
                # ...and the failure diagnostic gets the same fresh start:
                # "the install succeeded, we poked, and it STILL won't connect"
                # is exactly when the user needs the reason re-surfaced, and a
                # streak that already fired would otherwise stay latched silent.
                self.rearm_failure_diagnostic()

    def _note_listen_end(self, connected_at: float) -> bool:
        """Book the end of a connection that was up: healthy (re-arm the report) or a
        drop (remember how soon, for ``on_repeated_failure``). Returns healthy."""
        healthy = self._was_healthy(connected_at)
        if healthy:
            self._diag_fired = False
        elif not self._closing:
            self.dropped_after = self._now() - connected_at
        return healthy

    def _was_healthy(self, connected_at: float) -> bool:
        """Whether the connection that began at ``connected_at`` earned a backoff reset.

        It must have lasted at least :data:`MIN_HEALTHY_UPTIME` (exactly that
        counts) and, for a :attr:`WORKING_NEEDS_FRAME` peer, have delivered a frame.
        """
        return self._frame_seen and self._now() - connected_at >= MIN_HEALTHY_UPTIME

    def _report_connect_failure(self, message: str, *args: Any) -> None:
        """Log a retryable connect failure at the level the situation deserves.

        A reconnect that fails while the supervisor is *mid-restart* of this peer
        is not news — it is the restart working. Issue #340: updating the bridge
        node put five ``connection lost`` warnings in the Indigo log for a
        16-second outage the plugin had itself ordered.

        Three things this does NOT do, each load-bearing:

        * It does not stop the failure being **counted**.
          :meth:`_maybe_report_repeated_failure` fires on the same schedule
          either way, so the supervisor's own diagnostic still decides whether a
          restart that never came back gets reported.
        * It does not cover the ``logger.exception`` branch in :meth:`_run_loop`.
          An unexpected teardown is a bug in this client, not a refused connect,
          and a restart in progress is no reason to hide a traceback.
        * It does not cover :class:`ClientHalted` or :class:`HandshakeFailed` —
          in both the peer answered, which is the opposite of the premise.

        **The seam carries an obligation this class cannot enforce**: a
        supervisor that passes ``outage_expected`` must DEFER its own diagnostic
        (re-arm via :meth:`rearm_failure_diagnostic`) rather than drop it. Both
        supervisors here do; a third that did not would turn this from quieter
        into silent, and nothing below would notice.
        """
        if self._outage_is_expected():
            self.logger.debug(message, *args)
            return
        self.logger.warning(message, *args)

    def _outage_is_expected(self) -> bool:
        """Ask the supervisor whether it took this peer down on purpose.

        Absent seam (tests, any client built without a supervisor) means NO: a
        client with nobody to explain it never has an expected outage. Note this
        is not the remote-mode case — ``plugin.py`` passes the seam
        unconditionally, and in remote mode it is simply always ``False``,
        because the menus that open the window are gated on a managed server.

        A raising seam means no as well, and says so once per streak: the answer
        is only ever used to make a log line quieter, so the failure mode of the
        question must be the loud one — including when the question itself is
        what broke.
        """
        if self._outage_expected is None:
            return False
        try:
            return bool(self._outage_expected())
        except Exception:  # pylint: disable=broad-except
            # Absorbing: a supervisor predicate that raises. Load-bearing: this
            # is called from inside the run loop's failure handling, where an
            # escape would end reconnection for the life of the process — the
            # same reason _maybe_report_repeated_failure guards its own hook.
            if not self._outage_check_failed:
                self._outage_check_failed = True
                self.logger.warning(
                    "%s: the expected-outage check raised, so restart quieting is OFF for "
                    "this peer — every reconnect failure will be reported in full until it "
                    "connects again", self.PEER, exc_info=True)
            else:
                self.logger.debug("%s: the expected-outage check raised again", self.PEER)
            return False

    def _maybe_report_repeated_failure(self, attempt: int) -> None:
        """Fire ``on_repeated_failure`` once per streak, after ≥2 consecutive fails.

        ``attempt`` is 0 on the first failure, so ``>= 1`` means the second failure
        onward — enough to tell a real problem from a one-off blip (e.g. the server
        restarting) without emitting a diagnostic on every backoff cycle.
        """
        if self._on_repeated_failure is None or self._diag_fired or attempt < 1:
            return
        self._diag_fired = True
        try:
            self._on_repeated_failure(attempt + 1)
        except Exception:  # pylint: disable=broad-except  # pragma: no cover
            # diagnostics must not kill the run loop
            #
            # Absorbing: an injected supervisor diagnostic raising. Load-bearing:
            # it is called from inside the run loop's own failure handling, so an
            # escape leaves the except clause and ends _run_loop permanently. A
            # broken diagnostic must cost a log line, not the transport.
            self.logger.exception("on_repeated_failure hook raised")

    def rearm_failure_diagnostic(self) -> None:
        """Allow ``on_repeated_failure`` to fire again this streak.

        The hook is normally latched once per failure streak (reset when a healthy
        connection — see :meth:`_was_healthy` — ends, and by :meth:`resume`). A
        supervisor that *suppresses* one firing (e.g. during an
        expected restart) calls this to DEFER — not drop — the diagnostic, so a
        still-failing server surfaces its real error on the next cycle instead of going
        silent for the whole streak.
        """
        self._diag_fired = False

    def resume(self) -> None:
        """Clear the :class:`ClientHalted` latch so :meth:`run` can be started again.

        The halt exists so a version-skewed peer, or one whose frame is over the
        size limit, is not hammered forever; whoever fixed the cause (restarted the
        agent, updated the node, restarted matter-server) calls this — in practice
        through :meth:`resume_and_run`.

        This only clears the latch — it does **not** restart :meth:`run`. The
        caller owns the run task and must start a new one (that is also why
        calling it while a run loop is live is refused: the running loop would
        not pick it up, and clearing the flag mid-teardown is exactly the race
        the local latch in :meth:`_run_loop` guards against).

        Callers: :meth:`resume_and_run` (matter-server's way back, issue #403). The
        bridge side's answer to a version-skew halt is ``export_bridge.ExportBridge.revive_after_install``,
        which does not call this at all — it discards the halted client outright
        and builds a brand-new one via :meth:`export_bridge.ExportBridge.start`,
        sidestepping the "caller must start a new run task" contract above
        rather than satisfying it.
        """
        if self._running:
            self.logger.warning(
                "%s: the halted connection is still shutting down; try again in a few seconds",
                self.PEER)
            return
        self.logger.info("%s: halt cleared, reconnecting", self.PEER)
        self.halted = False
        self.halted_reason = None
        # The revived connection must be able to report ITS first failure: the
        # latch may still be set from the streak that ended in the halt.
        self.rearm_failure_diagnostic()

    async def resume_and_run(self) -> bool:
        """Clear a halt and start a fresh run loop. Run it ON the event loop.

        :meth:`resume` alone only clears the latch (issue #403): the loop that
        halted has already exited, so someone must start another. Hand this
        coroutine to ``AsyncRuntime.submit`` from any thread and treat the
        returned future like the original ``run()`` future. A retry that goes ahead
        finishes only when the client is closed or halts again, and then returns
        ``True``.

        Returns ``False`` at once, without connecting, when there is nothing to
        retry: the client is not halted (already resumed, e.g. by an earlier click)
        or is closing — both say so in the log — or :meth:`resume` refuses because
        the halted loop is still tearing down (it says so itself).
        """
        if not self.halted or self._closing:
            self.logger.info(
                "%s: the halted connection was not retried (%s)", self.PEER,
                "the plugin is closing it" if self._closing else "it is no longer halted")
            return False
        self.resume()
        if self.halted:
            return False
        await self.run()
        return True

    async def _wait_for_retry(self, delay: float) -> bool:
        """Wait ``delay`` seconds, or until :meth:`retry_now` wakes us — whichever
        is first. Returns whether the wake won.

        Races the injected ``self._sleep`` seam against ``_retry_event`` rather
        than replacing it: the test suite fakes ``sleep`` to control (and end)
        the backoff wait, and a wait that bypassed it outright would silently
        strand every one of those tests. Whichever side loses is cancelled.
        """
        sleep_task = asyncio.ensure_future(self._sleep(delay))
        wake_task = asyncio.ensure_future(self._retry_event.wait())
        done, pending = await asyncio.wait(
            {sleep_task, wake_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
            try:
                await task
            # The task being awaited is one WE just cancelled — the outer
            # task's own cancellation propagates from `asyncio.wait` above, so
            # this is not the swallow-a-real-cancel shape the explicit re-raise
            # at the top of _run_loop guards against. A sleep seam that refused
            # this cancellation would wedge here by its own fault, not ours.
            except asyncio.CancelledError:
                pass
        woken = wake_task in done
        if woken:
            # Cleared BEFORE the sleep-side raise below: both can legitimately
            # be `done` at once (the poke and the timeout landing together),
            # and a raise firing first would skip this clear entirely, leaving
            # the event armed to wrongly skip a FUTURE, unrelated backoff.
            self._retry_event.clear()
        if sleep_task in done and not sleep_task.cancelled():
            # Preserve the pre-existing behaviour of a sleep seam that raises —
            # `await self._sleep(delay)` used to propagate it directly.
            exc = sleep_task.exception()
            if exc is not None:
                raise exc
        return woken

    def retry_now(self) -> bool:
        """Cut the current backoff wait short. Safe to call from any thread.

        Returns whether the wake-up was actually handed to the run loop — the
        caller's log line must not claim "reconnecting now" over a poke that
        was declined (see ``plugin._install_bridge_node``).

        Callers: the post-install poke (``export_bridge.ExportBridge.retry_now``),
        which runs on the ``threading.Thread``
        the npm install happens on, not the asyncio loop. This never touches
        asyncio state directly — it hands the wake-up to the loop captured in
        :meth:`run` via ``call_soon_threadsafe`` and returns immediately.

        Declined (returns False — a poke that might be a no-op is not an
        error) when:

        * the client is not running, or is closing — there is no backoff wait to
          cut short, and setting the event now would only pre-arm the NEXT
          run's first wait for no reason;
        * the client is **halted**. A halt is fail-closed by design (§2/§3.1's
          terminal refusals): no retry is coming until a human — or
          :meth:`resume` — says otherwise, and a poke that quietly restarted the
          loop underneath that would defeat the point of halting at all. This
          includes the one halt an install actually remedies
          (``ERR_VERSION_MISMATCH`` — see ``bridge_client.TERMINAL_ATTACH_ERRORS``):
          :meth:`resume` only clears the latch and its own docstring says the
          caller must start a fresh ``run()`` task. That is :meth:`resume_and_run`
          (matter-server, #403) and ``ExportBridge.revive_after_install`` (the
          bridge); this seam does not attempt it.
        """
        if not self._running or self._closing or self.halted:
            return False
        loop = self._loop
        if loop is None:
            return False
        try:
            loop.call_soon_threadsafe(self._retry_event.set)
        except RuntimeError:
            # The loop closed between reading self._loop and this call —
            # shutdown racing an install thread. Nothing to wake; not an error.
            return False
        return True

    async def _connect_once(self) -> None:
        self.logger.debug("connecting to %s", self.uri)
        self._frame_seen = not self.WORKING_NEEDS_FRAME
        self._ws = await self._connect(self.uri)
        # Both peers push a BARE object as the first frame (no event/message_id
        # wrapper): matter-server's server_info, the bridge node's hello.
        try:
            try:
                first = await asyncio.wait_for(self._recv(), self.HELLO_TIMEOUT)
            except asyncio.TimeoutError:
                raise asyncio.TimeoutError(
                    f"no handshake frame within {self.HELLO_TIMEOUT:g}s from {self.uri} — "
                    "is another service on this port?") from None
            await self._handshake(first)
        except WS_ERRORS as exc:
            # A frame over the limit during the handshake (the bridge's attach
            # answer is the one that grows with the install) is as permanent as
            # one in the listen loop — same check, same halt (#403).
            halt = self._frame_too_big_halt(exc, "a handshake frame")
            if halt is None:
                raise
            raise halt from exc
        self._mark_connected()
        # Re-reconcile on every (re)connect so devices that changed (or that we
        # missed) while disconnected are corrected and 'unreachable' is cleared.
        # Scheduled as its own task so it doesn't block the listen loop; keep a
        # strong ref (else it can be GC'd) and log any failure rather than letting
        # it vanish into a never-retrieved task exception.
        if self._on_connect is not None:
            self._reconcile_task = asyncio.create_task(self._on_connect())
            self._reconcile_task.add_done_callback(self._on_reconcile_done)

    async def _listen(self) -> None:
        try:
            async for raw in self._ws:
                self._frame_seen = True
                self._handle_raw(raw)
        except WS_ERRORS as exc:
            # Halt only for the one case a retry cannot help: WE refused (we SENT
            # the 1009, `.sent.code`; `.rcvd` 1009 alone is the peer refusing a
            # frame we sent, which a reconnect does not resend) and nothing had
            # arrived yet, i.e. the node dump itself — matter-server's first frame
            # after its handshake — is over the limit. A 1009 after frames have
            # arrived is a one-off oversized frame; reconnecting fetches the dump
            # fine, so that stays an ordinary retried drop. (Assumes the node dump is
            # the first frame after matter-server's handshake; if the server ever
            # pushed an event before it, a 1009 on the dump would be retried as an
            # ordinary drop instead.) A client without
            # WORKING_NEEDS_FRAME (the bridge) starts every connection with
            # `_frame_seen` True, so it never takes this path.
            halt = None if self._frame_seen else self._frame_too_big_halt(
                exc, "the list of all Matter nodes")
            if halt is None:
                raise
            raise halt from exc

    def _frame_too_big_halt(self, exc: BaseException, what: str) -> Optional[ClientHalted]:
        """The halt for a close WE sent as 1009 (frame over the limit), else ``None``.

        Shared by the handshake and the listen loop so the two cannot drift.
        Only the SENT side counts: `.rcvd` 1009 alone is the peer refusing a frame
        we sent, which a reconnect does not resend.
        """
        if getattr(getattr(exc, "sent", None), "code", None) != CLOSE_MESSAGE_TOO_BIG:
            return None
        return ClientHalted(
            f"{what} from {self.PEER} ({self.uri}) is over the "
            f"{MAX_FRAME_BYTES // (1024 * 1024)} MiB this plugin accepts, so it can never be "
            f"received and a retry fails the same way. {self.FRAME_TOO_BIG_REMEDY}".rstrip(),
            reason="frame_too_big")

    def _handle_raw(self, raw: Any) -> None:
        """Decode and dispatch ONE frame, containing anything it throws.

        A malformed frame is the peer's bug, not a reason to drop a working
        connection: tearing down here would reconnect, re-attach, and very
        likely be handed the same bad frame again. Log it (with enough of the
        frame to identify it), drop it, keep listening.
        """
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError) as exc:
            self.logger.warning("%s: undecodable frame dropped (%s): %s",
                                self.PEER, exc, _truncate(raw))
            return
        self._handle_frame(frame)

    def _handle_frame(self, frame: Any) -> None:
        """Dispatch one already-decoded frame, containing anything it throws."""
        if not isinstance(frame, dict):
            self.logger.warning("%s: non-object frame dropped: %s", self.PEER, _truncate(frame))
            return
        try:
            self._dispatch(frame)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: anything the frame dispatch raises. NOT loop protection,
            # despite how it reads — the run-loop catch already provides that. What
            # this chooses is 'drop one frame, keep the connection' over teardown,
            # which would reconnect, re-attach, and very likely be handed the same
            # bad frame again.
            self.logger.warning("%s: frame dropped, dispatch raised (%s): %s",
                                self.PEER, exc, _truncate(frame))

    def _dispatch(self, frame: dict) -> None:
        if self._is_event(frame):
            self.last_event_ts = self._now()
            self._handle_event(frame)
            return
        if not self._is_response(frame):
            # Neither an event nor a response: not something this protocol has a
            # slot for. Silently returning made a peer talking a different
            # grammar look exactly like a healthy idle connection.
            self.logger.debug("%s: frame is neither event nor response, dropped: %s",
                              self.PEER, _truncate(frame))
            return
        mid = self._message_id_of(frame)
        fut = self._pending.get(mid)
        if fut is None:
            self._log_unmatched(frame, mid)
            return
        self._send_context.pop(mid, None)
        if not fut.done():
            try:
                fut.set_result(self._parse_result(frame))
            except Exception as exc:  # pylint: disable=broad-except
                # protocol-level failure → surface to the caller
                #
                # Absorbing: whatever _parse_result — a subclass hook — raises. This
                # swallows NOTHING: the exception is re-routed onto the waiting
                # caller's future, so the caller sees the real protocol error instead
                # of the generic ConnectionError a teardown would produce.
                fut.set_exception(exc)

    def _log_unmatched(self, frame: dict, mid: Optional[str]) -> None:
        """Log a response nobody is waiting for; errors loudly (BRIDGE_PROTOCOL §3.4).

        Fire-and-forget requests (``set_state``) still get a response, and an
        unnoticed failure there looks exactly like "the ecosystem shows stale
        state" — so an unmatched *error* is a warning, never a silent drop.

        The warning names the request when we still have a note for it: a bare
        ``message_id`` is not something anybody can act on, and "which device?"
        is the first question the log line has to answer.
        """
        context = self._send_context.pop(mid, None)
        described = f"{context} (message_id={mid})" if context else f"message_id={mid}"
        error = self._error_of(frame)
        if error is None:
            self.logger.debug("%s: unmatched response (%s)", self.PEER, described)
        else:
            code, details = error
            self.logger.warning(
                "%s error for an un-awaited request [%s]: %s %s",
                self.PEER, described, code, details,
            )
        if self._on_late_response is None:
            return
        if error is None:
            try:
                result = self._parse_result(frame)
            # pylint: disable-next=broad-exception-caught
            except Exception:  # pragma: no cover - defensive, frame already logged above
                self.logger.debug("%s: late response (%s) could not be parsed, dropping",
                                  self.PEER, described)
                return
        else:
            result = None
        late = LateResponse(mid, context, error, result)
        try:
            self._on_late_response(late)
        # pylint: disable-next=broad-exception-caught
        except Exception:  # a caller's late-response handling must not kill the loop
            self.logger.exception("on_late_response hook raised")

    def _remember_send_context(self, message_id: Optional[str], context: Any) -> None:
        """Note what the request is, for :meth:`_log_unmatched` to describe it
        if the answer arrives late (P1). Two callers, two shapes of "late":
        called while the caller is still awaiting the response (#23) — the
        request only becomes genuinely un-awaited later, if/when its own
        ``wait_for`` times out; or called on a request the caller never
        awaits at all, e.g. ``BridgeClient.set_state`` (§3.4), which is
        fire-and-forget from the moment it's sent.

        Bounded and FIFO: a peer that never answers would otherwise grow this
        map for the lifetime of the plugin.
        """
        if message_id is None:
            return
        self._send_context[message_id] = context
        while len(self._send_context) > SEND_CONTEXT_LIMIT:
            del self._send_context[next(iter(self._send_context))]

    def _on_reconcile_done(self, task: "asyncio.Task") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.logger.exception(exc)  # on_connect failed — surface, don't swallow

    def _mark_connected(self) -> None:
        """Flip the liveness flags. Idempotent — handshake hooks may call it early."""
        self.connected = True
        self._connected_event.set()
        # Per-streak, like `_diag_fired`: a supervisor whose seam raised before
        # and works now must be able to report a LATER breakage.
        self._outage_check_failed = False
        # A poke armed while we were previously connected has done its job the
        # moment a connection exists. Usually _wait_for_retry consumed it on
        # the way here; this covers the path no backoff wait ever consumes —
        # close() then a fresh run() — where a stale arm would otherwise skip
        # the new loop's first legitimate backoff.
        self._retry_event.clear()

    def _mark_disconnected(self) -> None:
        was_connected = self.connected
        self.connected = False
        self._connected_event.clear()
        # fail any in-flight requests so callers don't hang
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(f"{self.PEER} disconnected"))
        self._pending.clear()
        # Notes about un-awaited requests on a socket that is gone can never be
        # matched now; keeping them would only mislabel a later message_id.
        self._send_context.clear()
        # Notify only on a genuine drop of a live connection — not on a failed
        # initial connect (was never connected) nor an intentional close().
        if was_connected and not self._closing and self._on_disconnect is not None:
            try:
                self._on_disconnect()
            except Exception as exc:  # pylint: disable=broad-except  # pragma: no cover
                # callback must not kill the loop
                #
                # Absorbing: an injected on_disconnect callback raising. Genuinely
                # load-bearing: this runs inside run()'s per-iteration FINALLY, and an
                # exception from a finally escapes the iteration entirely and ends
                # _run_loop — no reconnect, ever.
                self.logger.exception(exc)

    # ------------------------------------------------------------------
    # Subclass hooks — the handshake and the frame vocabulary
    # ------------------------------------------------------------------
    async def _handshake(self, first: Any) -> None:
        """Complete the peer's handshake, given its bare first frame.

        Called with the socket open but before the listen loop starts, so a hook
        that needs a response must use :meth:`_handshake_request`. Raise
        :class:`ClientHalted` to refuse the peer outright.
        """
        raise NotImplementedError

    def _is_event(self, frame: dict) -> bool:
        """True if this frame is an unsolicited event."""
        raise NotImplementedError

    def _is_response(self, frame: dict) -> bool:
        """True if this frame answers a request."""
        raise NotImplementedError

    def _message_id_of(self, frame: dict) -> Optional[str]:
        """The correlation id carried by a request or response frame."""
        raise NotImplementedError

    def _parse_result(self, frame: dict) -> Any:
        """Return a response's payload, or raise the protocol's error type."""
        raise NotImplementedError

    def _error_of(self, frame: dict) -> Optional[tuple]:
        """``(code, details)`` if this response carries an error, else ``None``."""
        raise NotImplementedError

    def _handle_event(self, frame: dict) -> None:
        """Deliver an inbound event to whatever the subclass wires it to."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------
    async def _request_frame(self, frame: dict, timeout: float, context: Any = None) -> Any:
        if self._ws is None or not self.connected:
            raise ConnectionError(f"{self.PEER} not connected")
        mid = self._message_id_of(frame)
        # Noted BEFORE the send goes out: an answer that beats this coroutine
        # back to the loop is still matched by _dispatch (via _pending) and
        # pops the note there, same as any other response — this only matters
        # for the answer that arrives AFTER `timeout` gives up below.
        if context is not None:
            self._remember_send_context(mid, context)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._send_frame(frame)
            return await asyncio.wait_for(fut, timeout)
        finally:
            # Only _pending is unregistered here — _send_context is deliberately
            # left standing so a late answer to THIS abandoned request still has
            # its note when _log_unmatched sees it (issue #23).
            self._pending.pop(mid, None)

    async def _handshake_request(self, frame: dict, timeout: float,
                                 what: str = "handshake request") -> Any:
        """Send a request and pump the socket inline until its response lands.

        Only for :meth:`_handshake`: the listen loop is not running yet, so there
        is no dispatcher to resolve a pending future. Any other frame seen while
        waiting goes through the normal dispatcher rather than being dropped.

        ``what`` names the request in the timeout message — a bare
        ``TimeoutError`` stringifies to nothing at all.
        """
        mid = self._message_id_of(frame)
        await self._send_frame(frame)

        async def _pump() -> Any:
            while True:
                incoming = await self._recv()
                if isinstance(incoming, dict) and self._is_response(incoming) \
                        and self._message_id_of(incoming) == mid:
                    return self._parse_result(incoming)
                self._handle_frame(incoming)

        try:
            return await asyncio.wait_for(_pump(), timeout)
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError(
                f"{what} not answered within {timeout:g}s by {self.PEER} ({self.uri})") from None

    # ------------------------------------------------------------------
    # Lifecycle helpers
    # ------------------------------------------------------------------
    async def wait_connected(self, timeout: float = 30.0) -> None:
        await asyncio.wait_for(self._connected_event.wait(), timeout)

    async def close(self) -> None:
        self._closing = True
        await self._close_socket()
        self._mark_disconnected()

    async def _close_socket(self) -> None:
        """Close the socket, best effort.

        Called on every teardown path including ones that are already handling a
        failure — an exception raised while closing an already-broken socket
        would replace the real error with a meaningless one.
        """
        if self._ws is None:
            return
        try:
            await self._ws.close()
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.debug("%s: closing the socket raised %s; dropping it anyway",
                              self.PEER, exc)

    # ------------------------------------------------------------------
    # Low-level IO
    # ------------------------------------------------------------------
    async def _send_frame(self, frame: dict) -> None:
        await self._ws.send(json.dumps(frame))

    async def _recv(self) -> Any:
        return json.loads(await self._ws.recv())
