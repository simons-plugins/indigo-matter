"""The outbound export engine — Indigo device changes ⇄ the bridge node.

``plugin.py`` and its mixins stay UI/lifecycle glue: they own the Indigo
callbacks and nothing else. Everything those callbacks *mean* for export lives here — when the
:class:`bridge_client.BridgeClient` exists at all, what the desired endpoint set
is, how a device change becomes a ``set_state``, and how an ecosystem command
becomes an ``indigo.*`` call. A bare ``§N`` below is ``docs/BRIDGE_PROTOCOL.md``.

Four disciplines worth knowing before editing:

* **The client exists only while something is exported (XG5).** A fresh install
  is inert: no allow-list, no socket, no log noise. The dialog transitions
  empty↔non-empty mid-session, so :meth:`ExportBridge.exports_changed` starts
  and stops the client rather than the plugin's ``startup`` deciding once. In E3
  the bridge *node* is started by hand — launchd is E7 — so "not running" is the
  normal case and is reported once per streak, not once per retry.

* **The store is not the guard; :func:`export_catalog.classify` is.** The
  endpoint provider re-classifies every entry on every attach (the E2 handover's
  standing requirement). An allow-list entry is a user *declaration*, made at
  some point in the past against a device that has since been deleted, disabled,
  reconfigured, or taken over by another plugin. Sending the node a spec built
  from a stale declaration is how an accessory ends up controlling the wrong
  thing.

* **A role the plugin cannot bridge is skipped, loudly, not sent.** E4 made
  ``export_handlers`` total over the v1 §4.2 enum, so this no longer fires for
  anything a user can select — but it is the guard for a role a *future*
  protocol version adds, and for an allow-list blob restored from a newer
  install. An unknown role fails the *whole* ``attach`` on the node side (E3a),
  so one such export would silently un-export every working one.
  Skip-with-warning keeps the blast radius at one device, and the count is
  surfaced in the dialog's status line.

* **Nothing here may block Indigo's thread.** ``deviceUpdated`` runs on Indigo's
  callback thread for *every* device on the server. State pushes are submitted
  to the loop and never awaited (§3.4); the result is logged by a done-callback
  so a failed push is never silent.

* **...and nothing here may block the loop either.** The reverse direction has
  the same rule and one fewer guarantee: whether ``indigo.*`` device *commands*
  are safe from a non-Indigo thread is unverified from the docs. Bulk Indigo IPC
  is kept off the loop (:meth:`ExportBridge.endpoint_specs` runs in an executor)
  and since E5 so is the inbound direction: :meth:`ExportBridge.on_command`
  hands the whole ``indigo.*`` call to a **single-threaded** executor. One
  worker, not a pool, because §4.2 commands are per-device state changes and a
  pool would let two of them for the same accessory land out of order — a
  `setLevel 20` overtaking a `setLevel 80` leaves the lamp permanently wrong.
  One worker gives global FIFO, which trivially contains per-device FIFO, and
  costs nothing: these are human-paced button presses, not a data feed.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

import bridge_agent
import bridge_health
import bridge_protocol
import ct_bounds
import ct_learner
import export_catalog
import export_handlers
from bridge_client import TERMINAL_ATTACH_ERRORS, BridgeClient, StaleConnection, attach_timeout_for
from server_process import compare_versions
from ws_json_client import MIN_HEALTHY_UPTIME, WS_ERRORS
# Re-exported for existing callers of export_bridge.<name> — describe_fabric is
# used by pairing_menu_mixin.py/pairing_page.py/plugin.py; the rest are used by
# tests poking module internals directly. All moved to bridge_health.py with
# the rest of the health band (refactor B2); kept importable here so every
# existing `export_bridge.X`/`bridge_mod.X` reference still resolves.
# Re-exported so `bridge_mod.<name>` keeps resolving in the export suite, which
# reaches these through the module it used to import them from (29 references).
# TEST-FACING ONLY since this split: production callers of `describe_fabric`
# (pairing_menu_mixin, pairing_page, plugin) were repointed at `bridge_health`
# in the same change, so nothing shipped depends on this surface. It should
# shrink to nothing the next time the export tests are touched.
from bridge_health import (  # pylint: disable=unused-import
    FABRIC_SLOT_COUNT, HEALTH_DEVICE_NAME, HEALTH_DEVICE_TYPE_ID, HEALTH_UNKNOWN,
    VENDOR_NAMES, _create_health_device, _fabric_slot_key, _find_health_device_only,
    describe_fabric)
from bridge_protocol import EndpointSpec, published_id_for

#: Deadline for ONE §5 command dispatch, in seconds. Generous: an Indigo device
#: command is a synchronous IPC round trip that may itself be waiting on a radio,
#: and a bridge that gave up early would report a failure the house then went and
#: performed anyway. Short enough that a genuinely wedged worker is named while
#: the user is still looking at the log.
COMMAND_TIMEOUT = 30.0

#: How long the command worker waits for the node's answer to ``command_begin`` before it
#: refuses to run a lock command (#426 / ADR-0023). **It must equal the bridge node's permission
#: window (``bridge-node/src/ws-server.ts``, 5 s) and never be shorter**: a ``command_begin``
#: takes its turn behind every earlier frame on the socket (an attach reconcile, an endpoint
#: being added or removed), so a shorter wait would fail healthy lock commands around a plugin
#: reload or an export edit. It costs no safety, because the node refuses anything it handles
#: after 5 s. The plugin has no clock that can PERMIT a command; this wait can only refuse one.
COMMAND_BEGIN_WAIT = 5.0

#: The ``reason`` of a ``command_result`` with ``ok: false`` (#426 / ADR-0023). Short and
#: distinct, because the node logs it next to the controller's failed invoke.
REASON_NOT_EXPORTED = "not exported"
REASON_ROLE_NOT_BRIDGED = "role not bridged"
REASON_BRIDGE_STOPPING = "bridge stopping"
REASON_DEVICE_GONE = "device not found"
REASON_LOOKUP_FAILED = "device lookup failed"
REASON_DISPATCH_FAILED = "dispatch failed"
REASON_NOT_DEFINED = "command not defined"
REASON_NO_CHANGE = "no change"
REASON_COMMAND_FAILED = "command failed"
#: The three ways permission to run a lock command can be withheld.
REASON_REFUSED = "refused"
REASON_NO_PERMISSION_ANSWER = "no permission answer"
REASON_CONNECTION_CHANGED = "connection changed"

#: A refusal key that is NOT a wire reason: the plugin could not even put the question to the node
#: (no loop, no scheduling). The node is told ``no permission answer``, but the Indigo log says
#: what actually happened.
_REFUSAL_COULD_NOT_ASK = "could not ask"

#: What each permission refusal means, in the words the Indigo log gives the user. None claims more
#: than the plugin can know: it only knows what it was (or was not) told, and that the node
#: fails the controller's invoke on its own clock.
_PERMISSION_REFUSAL_TEXT = {
    REASON_REFUSED: "the bridge node no longer allows it to run (it arrived too late or the node "
                    "had given up on it), so the controller (e.g. Apple Home) was or will be "
                    "told it failed",
    REASON_NO_PERMISSION_ANSWER: "no permission came from the bridge node (it did not reply "
                                 "within 5 seconds), so the controller (e.g. Apple Home) was "
                                 "or will be told it failed",
    REASON_CONNECTION_CHANGED: "the connection to the bridge node dropped or was restarted after "
                               "the command arrived, so the controller (e.g. Apple Home) was or "
                               "will be told it failed",
    _REFUSAL_COULD_NOT_ASK: "the plugin could not ask the bridge node for permission (its event "
                            "loop was not available), so the controller (e.g. Apple Home) was or "
                            "will be told it failed",
}
#: Used for a refusal with no entry above (the bridge is stopping).
_PERMISSION_REFUSAL_FALLBACK = ("the bridge is stopping, so the controller (e.g. Apple Home) "
                                "will be told it failed")

#: How long an outage stays "the restart we ordered" (issue #340). Generous
#: against the ~16s a real bounce took from plist write to completed attach,
#: because the two directions cost differently: too long is one deferred
#: diagnostic, too short is the log noise this exists to remove. Bounded by a
#: MONOTONIC deadline, and closed early by an attach, a refusal or a stop —
#: the expiry is the backstop, not the mechanism.
EXPECTED_RESTART_WINDOW = 30.0

#: How many dispatches may be outstanding before the watchdog says so. The
#: worker is single-threaded, so anything above a couple means work is stacking
#: up behind something that is not returning.
COMMAND_QUEUE_WARN = 3

#: Pref key holding the size of an un-export whose ``attach`` never landed
#: (XAC7). Absent or 0 means there is nothing owed to the node. An int rather
#: than a bool because the §3.1 attach that discharges it has to size its own
#: deadline over the removals — see :func:`bridge_client.attach_timeout_for`.
PREF_PENDING_REPLACE_ALL = "matterExportPendingReplaceAll"

#: Halt reasons a bridge reinstall/restart genuinely fixes (issue #154). Both
#: name the SAME failure — the plugin and the node's protocol versions disagree
#: — reached through two different paths that end up latching two different
#: strings into :attr:`bridge_client.BridgeClient.halted_reason`:
#:
#: * the handshake ``hello`` (``bridge_client._handshake``) compares protocol
#:   versions before an attach is ever sent and raises ``ClientHalted`` with the
#:   literal ``"version_skew"`` (bridge_client.py:258-262);
#: * an attach the node refuses with ``bridge_protocol.ERR_VERSION_MISMATCH``
#:   (its own string, ``"version_mismatch"``) is one of
#:   :data:`bridge_client.HALTING_ATTACH_ERRORS`, so
#:   ``_handle_attach_refused`` (bridge_client.py:403) halts with
#:   ``reason=code`` — i.e. the reason string is ``"version_mismatch"`` itself.
#:
#: ``bridge_client.TERMINAL_ATTACH_ERRORS[ERR_VERSION_MISMATCH]``'s own remedy
#: text names *Install/update the Matter bridge* as the way to get the paired
#: bridge-node release — so both reason strings are revived here, on the way
#: back from exactly that. The other member of
#: ``HALTING_ATTACH_ERRORS``, ``mass_removal_refused``, is deliberately NOT in
#: this set: its remedy is about the allow-list, not the node process, and
#: reviving it after an install would silently rebuild a client that attaches
#: into the exact same refusal a reinstall cannot touch.
REVIVABLE_HALT_REASONS = frozenset({"version_skew", bridge_protocol.ERR_VERSION_MISMATCH})

#: Slack :meth:`ExportBridge.reattach` (#246) adds on top of the attach's own
#: :func:`bridge_client.attach_timeout_for` deadline before giving up on the
#: ``Future`` that carries it, so the OUTER wait is never the tighter of the
#: two deadlines — the same headroom reasoning as
#: :data:`bridge_client.REBUILD_TIMEOUT_HEADROOM` — a fixed headroom, not a
#: ratio (a ratio reading would prescribe 1.5x here, not +5.0).
REATTACH_RESULT_HEADROOM = 5.0

#: PRD §5.5's wholesale export switch. **Absent means ON**, because it arrived in
#: E6 and every install that predates it already has a working allow-list; a
#: missing key reading as "off" would silently un-run everyone's export on
#: upgrade. Explicitly off means: build no client, start no agent, and — the
#: part that is easy to get wrong — **un-export nothing**. Turning a switch off
#: is not the same statement as emptying the allow-list (PRD §7), and answering
#: it with the §3.1 mass removal would delete every accessory from every paired
#: ecosystem, taking their names, rooms and automations with them. Off means the
#: accessories stop being *updated* and go unreachable, which is recoverable by
#: ticking the box again.
PREF_EXPORT_ENABLED = "exportEnabled"

#: Consecutive ``get_status`` poll FAILURES (distinct from ``_disconnect_ticks``
#: — the client stays ``attached`` for a wedged node whose socket is up but
#: whose responses time out) before the bridge health device is marked
#: ``unknown`` (issue #286 review finding 2). 2, the same shape as
#: ``TestNodeWarnings``' one-bad-poll tolerance: a single blip is not itself
#: news, but a second one back-to-back means nothing has actually been
#: OBSERVED in ~30s, and a stale "healthy"/"churning" reading is worse than
#: an honest "unknown".
HEALTH_POLL_FAIL_TICKS = 2

#: #379 — the shortest gap between two ``upsert_endpoint`` retries for one exported device that
#: the node could not build (a failure listed in ``failedEndpoints`` with no endpoint behind the
#: device). A retry is triggered by that device changing state, which for a busy sensor is many
#: times a minute; the node's own failure is not going to clear that fast, and each retry is a
#: full create attempt on the node.
EXPORT_RETRY_INTERVAL = 60.0

#: #379 — how often the status poll retries a device whose create/recreate failed and which has had
#: no state change to trigger one. Gentler than :data:`EXPORT_RETRY_INTERVAL` because nothing
#: asked for it: each attempt is a full create on the node, and a permanent failure (a bad
#: device) would otherwise be re-attempted every minute for ever. The node's own reconcile at
#: every reconnect is the other backstop.
EXPORT_BACKGROUND_RETRY_INTERVAL = 300.0

#: #379 — how often the plugin re-sends the attach that carries an un-export the node could not
#: finish, while the socket stays up. Rare on purpose: each one is a full reconcile.
UN_EXPORT_RETRY_INTERVAL = 300.0

#: #379 — the stages an ``upsert_endpoint`` retry can fix: the node holds no endpoint for the device.
RETRYABLE_FAILURE_STAGES = frozenset({bridge_protocol.STAGE_CREATE, bridge_protocol.STAGE_RECREATE})

#: #379 — ``ExportBridge.failure_report_state`` values.
FAILURES_COMPLETE = "complete"
FAILURES_INCOMPLETE = "incomplete"
FAILURES_UNSENT = "unsent"

#: #379 — what each ``failedEndpoints`` stage means in a log line, WITHOUT the accessory's fate
#: (the entry's ``live`` flag supplies that). Keyed on the closed ``bridge_protocol.STAGE_*`` set.
FAILURE_STAGE_TEXT = {
    bridge_protocol.STAGE_CREATE: "could not be added as a Matter accessory",
    bridge_protocol.STAGE_STATE: "was added, but its current state could not be applied, so it may "
                                 "show stale state",
    bridge_protocol.STAGE_UPDATE: "could not be updated (its name, availability or state did not apply)",
    bridge_protocol.STAGE_RECREATE: "could not be rebuilt (its Matter device type changed, or it "
                                    "gained a battery)",
    bridge_protocol.STAGE_REKEY: "could not be moved onto this device, or its commands could not be "
                                 "wired back to Indigo",
    bridge_protocol.STAGE_REMOVE: "could not be removed",
}


class ExportBridge:
    """Owns the bridge client and everything the Indigo callbacks mean for it.

    :param store: the :class:`export_store.ExportStore` allow-list.
    :param runtime: the :class:`async_runtime.AsyncRuntime` the client runs on.
    :param logger: the plugin logger.
    :param prefs_getter: callable returning the *current* prefs mapping — a
        callable, not the mapping, for the same reason ``ExportStore`` takes one
        (Indigo rebinds ``pluginPrefs`` when a config dialog is saved).
    :param plugin_version: reported to the node in ``attach`` (§3.1).
    :param plugin_id: this plugin's bundle id — the catalog's loop guard.
    :param device_getter: ``id → indigo device or None``. Injected so this
        module unit-tests without the Indigo runtime.
    :param client_factory: builds the :class:`BridgeClient`; injected for tests.
    :param save_prefs: flush callable for the prefs mapping, so the pending
        un-export flag survives a crash. Injected for the same reason
        ``ExportStore`` takes one.
    :param executor_factory: builds the command executor; injected so tests can
        run dispatches inline instead of on a thread.
    :param agent_start: called on the empty→non-empty transition, before the
        client is built — the E7 LaunchAgent seam (XG5/XAC1). Blocking (launchctl
        and file I/O), so it runs on whichever Indigo thread changed the
        allow-list, never on the loop.
    :param agent_stop: called after an un-export has actually landed and the
        socket is closed. Awaited off the loop by the un-export coroutine.
    :param agent_diagnose: called when the node stops answering; returns a
        sentence naming what the agent found (and may revive a dead job), or
        ``None`` when it has nothing to add. Purely advisory — export degrades,
        the inbound controller is untouched.
    :param health_device_finder: finds the standing ``matterBridgeHealth``
        device WITHOUT creating one (issue #286); injected so this module
        unit-tests without the Indigo runtime, the same reason
        ``device_getter`` is. Forwarded to :class:`bridge_health.BridgeHealthReporter`
        — every "nothing observed" path uses this one, see
        :meth:`bridge_health.BridgeHealthReporter._find_health_device`.
    :param health_device_factory: CREATES the ``matterBridgeHealth`` device.
        Forwarded to :class:`bridge_health.BridgeHealthReporter`; only ever
        called after ``health_device_finder`` has confirmed none exists —
        see :meth:`bridge_health.BridgeHealthReporter._ensure_health_device`.
    """

    # The seams ARE the API, exactly as BridgeClient's callbacks are.
    # pylint: disable=too-many-arguments
    def __init__(self, store, runtime, logger, prefs_getter: Callable[[], dict], *,
                 plugin_version: str = "unknown",
                 plugin_id: str = export_catalog.DEFAULT_PLUGIN_ID,
                 device_getter: Optional[Callable[[int], Any]] = None,
                 client_factory: Optional[Callable[..., BridgeClient]] = None,
                 save_prefs: Optional[Callable[[], None]] = None,
                 executor_factory: Optional[Callable[[], Any]] = None,
                 agent_start: Optional[Callable[[], None]] = None,
                 agent_stop: Optional[Callable[[], None]] = None,
                 agent_diagnose: Optional[Callable[[], Optional[str]]] = None,
                 health_device_finder: Optional[Callable[[], Any]] = None,
                 health_device_factory: Optional[Callable[[], Any]] = None,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._store = store
        self._runtime = runtime
        self._logger = logger
        #: Clock for the expected-restart deadline only. MONOTONIC, matching
        #: `WsJsonClient`'s own `now=`: the deadline is never compared against
        #: anything persisted, and with a wall clock a backwards NTP step (macOS
        #: STEPS rather than slews a large offset, which is what a Mac waking
        #: with RTC drift does) would extend the window by the size of the step —
        #: turning a 30s quiet into a multi-minute one on both peers at once.
        #: Injectable so the expiry can be tested by moving time rather than by
        #: poking the deadline, which is what let a never-expiring window pass.
        self._now = now
        self._prefs_getter = prefs_getter
        self._plugin_version = plugin_version
        self._plugin_id = plugin_id
        self._device_getter = device_getter or (lambda dev_id: _indigo_device(dev_id, logger))
        #: The lookup `_spec_for` uses: unlike ``_device_getter`` (``None`` for "absent" AND for "Indigo
        #: failed to answer", which every other caller can live with) it RAISES for the second, so a
        #: failed lookup is never mistaken for a deletion. Two callers rely on that: `_spec_for` (the
        #: endpoint build) and `_apply_command` (a command for a device Indigo may fail to read).
        #: An injected getter answers both questions itself: ``None``/``KeyError`` means gone, any
        #: other exception means the lookup failed.
        self._device_lookup = device_getter or (lambda dev_id: _indigo_device_strict(dev_id))
        #: The Indigo name of each device a command last reached, so a log line written on the
        #: event loop (which must not do Indigo IPC) can still name the device.
        self._command_labels: dict[int, str] = {}
        #: Device ids whose last lookup FAILED (not "absent"), so the warning is once per streak.
        self._lookup_failed_said: set[int] = set()
        #: The `matterBridgeHealth` device band (issue #286/#288, refactor B2)
        #: — split into its own collaborator; see `bridge_health.py`. Holds a
        #: back-reference to `self` rather than copying state, because three
        #: of the attributes it reads (`_disconnect_ticks`, `_halted_reported`,
        #: `_recovery_reported`) are latches SHARED with the rest of this
        #: class — see the module docstring there for why a copy would be
        #: wrong.
        self._health = bridge_health.BridgeHealthReporter(
            self, health_device_finder=health_device_finder,
            health_device_factory=health_device_factory)
        self._client_factory = client_factory or BridgeClient
        self._save_prefs = save_prefs
        self._executor_factory = executor_factory or _command_executor
        self._agent_start = agent_start
        self._agent_stop = agent_stop
        self._agent_diagnose = agent_diagnose
        #: Whether THIS plugin session has brought the bridge agent up. Gates
        #: the stop (see :meth:`_stop_agent`) so a session that never started it
        #: never boots one out.
        self._agent_started = False
        #: The user stopped the bridge node from the menu (#342). The client keeps
        #: dialling a node nobody wants up, so while this is set that outage is
        #: expected: per-attempt lines drop to debug and :meth:`_on_unreachable`
        #: says ONE info line. Cleared before any agent start and on attach, so a
        #: start that fails after a stop still reports its real error in full.
        self._stopped_by_user = False
        self._stopped_notice_shown = False

        #: The live client, or ``None`` while nothing is exported (XG5).
        self.client: Optional[BridgeClient] = None
        #: Last reason each device was skipped by the provider, so a permanent
        #: skip (an unbridgeable role) logs once, not on every reconnect.
        self._skipped: dict[int, str] = {}
        #: Issue #274 — device ids `_spec_for` found with NO Indigo device
        #: behind them, queued here because the discovery happens inside
        #: `endpoint_specs()`, which runs before the attach that is about to
        #: carry them has completed — too early for an explicit
        #: `remove_endpoint` to land (`_live_client` refuses it). Drained by
        #: :meth:`_on_attached`, the first later moment the socket can
        #: actually carry the command.
        self._confirmed_deleted: set[int] = set()
        #: The reason set behind the last "NONE of them can be bridged" warning,
        #: so that state — which since #141 costs every accessory in every paired
        #: ecosystem — is announced once per cause rather than per reconnect.
        self._wholly_unbridgeable: str = ""
        #: Consecutive watchdog ticks seen disconnected.
        self._disconnect_ticks = 0
        #: Set once the "the node is not running" line has been said for this
        #: outage, so a manually-started-later node does not fill the log first.
        self._unreachable_reported = False
        self._bridge_drift_reported = False
        #: Same latch shape, one per condition that persists until a human or a
        #: reconnect changes it. Each is cleared by :meth:`_on_attached`, which
        #: is the only event that means "whatever that was, it is over".
        #: Without them the watchdog says the same sentence every 15s forever,
        #: and a halted bridge says it again for every device change in the
        #: house — burying the one line that would explain the outage.
        self._halted_reported = False
        self._recovery_reported = False
        #: The last attach-refusal code reported, so a *transient* refusal —
        #: which reconnects on the normal backoff and refuses again — is said
        #: once per streak rather than once per cycle.
        self._refusal_reported: Optional[str] = None
        #: Issue #340 — while WE are restarting the node (an install/update), an
        #: outage is the restart working, not the node failing. Until this
        #: monotonic deadline :meth:`_on_unreachable` says one line and DEFERS
        #: its diagnostic instead of dumping the node's error log, and the
        #: client's per-attempt reconnect warnings drop to debug. NOT one of the
        #: latches above: those are cleared only by an attach, while this is
        #: also closed by a refusal, by a stop, and by its own expiry — because
        #: each of those is separately evidence the bounce is not in flight.
        self._restart_expected_until = 0.0
        #: Dedups the one "restarting…" line to once per window.
        self._restart_notice_shown = False
        #: Device ids whose ``device_updated`` is currently failing, so a stuck
        #: device does not write a traceback per state change.
        self._update_failed: set[int] = set()
        #: ``device id → the §4.2 keys it has stopped reporting``. Same latch
        #: shape, because the condition persists: a dead battery does not
        #: un-die, and every subsequent change of that device would say it again.
        self._stopped_keys: dict[int, frozenset] = {}
        #: ``device id → the last no-op reason its role gave``, so a command an
        #: ecosystem repeats (a user pressing stop three times) says it once.
        self._no_op_reported: dict[int, str] = {}
        #: Issue #379 — the node's current ``failedEndpoints`` list, keyed by accessory
        #: identity (``publishedAs``), as of the last status read; empty until a node that SENDS
        #: the list has been read. A plain in-memory snapshot so the export dialog and the
        #: state-push path read it with no I/O. Replaced wholesale by
        #: :meth:`_apply_export_failures`; never edited anywhere else.
        self._export_failures: dict[str, Any] = {}
        #: The device ids that had a live endpoint at that same read (``status.endpoints``): a
        #: device with a failure entry and no endpoint cannot take ``set_state``.
        self._endpoint_device_ids: frozenset = frozenset()
        #: ``identity → (stage, live, device id, label)`` of the failure last SAID, so a standing
        #: failure is one line per streak, not one per 15s poll. Deliberately NOT cleared by
        #: :meth:`_on_attached` — see there.
        self._failure_said: dict[str, tuple] = {}
        #: How many unreadable failure entries the last warning covered (0 = none said).
        self._failure_unreadable_said = 0
        #: Issue #379 retry bookkeeping: device id → monotonic time of its last
        #: ``upsert_endpoint`` retry, and the ids with one in flight right now.
        self._retry_last: dict[int, float] = {}
        self._retry_inflight: set[int] = set()
        #: Devices whose state changed while a retry was rate-limited or in flight; see
        #: :meth:`_retry_failed_export` for how that change still reaches the node.
        self._retry_dirty: set[int] = set()
        #: ``device id → monotonic time its failure was first seen`` (the background retry's clock).
        self._failure_seen: dict[int, float] = {}
        #: ``(device id, error code)`` pairs whose retry failure has been WARNED, one per streak.
        self._retry_warned: set = set()
        #: What the snapshot is worth (:data:`FAILURES_COMPLETE` / ``INCOMPLETE`` / ``UNSENT``).
        self._failure_kind = FAILURES_UNSENT
        #: One warning per streak when the failure handler itself raised.
        self._failure_handler_warned = False
        #: Guards the snapshot, the said-latch and the retry bookkeeping above: they are touched
        #: from the loop thread (poll, retries) and from Indigo threads (``reattach``,
        #: ``device_updated``). Re-entrant because the handler logs while holding it.
        self._failure_lock = threading.RLock()
        #: An un-export the node could not finish is outstanding on a LIVE client (#379); see
        #: :meth:`_retry_stuck_un_export`.
        self._debt_stuck = False
        #: ``(stuck count, unconfirmable)`` the "NOT finished" warning last said, so it is said
        #: when the debt first sticks or that pair changes, not at every retry.
        self._debt_stuck_said: Optional[tuple] = None
        self._debt_retry_last: Optional[float] = None
        self._debt_retry_inflight = False
        #: True while a retry's failure has been warned (once per streak).
        self._debt_retry_warned = False
        #: True while :meth:`reattach` has an attach in flight.
        self._reattaching = False
        #: The allow-list size as of the last :meth:`exports_changed`. The
        #: un-export path needs it: by the time it runs the store is already
        #: empty, and its attach deadline has to cover REMOVING that many
        #: endpoints (see :func:`bridge_client.attach_timeout_for`).
        self._last_export_count = len(store)
        #: ``device id → the §4.2 states last actually PUSHED to the node``.
        #: What ``device_updated`` diffs against, instead of the previous Indigo
        #: reading — see :meth:`device_updated`. Bounded by the allow-list:
        #: entries are seeded when a spec is built and dropped when the export
        #: is removed or skipped.
        self._pushed: dict[int, dict] = {}
        #: True while :meth:`_replace_all_then_stop`'s coroutine is in flight.
        #: :meth:`start` must not build a second client underneath it.
        self._un_exporting = False
        #: Set when :meth:`start` was called during an un-export, so the client
        #: is created once that finishes rather than never.
        self._start_after_un_export = False
        #: The single worker §5 commands are dispatched on; built on first use.
        self._executor: Optional[Any] = None
        #: Set once :meth:`stop` has run, so a coroutine still queued on the
        #: loop cannot rebuild the executor we just shut down and leave a live
        #: worker thread behind a "stopped" bridge.
        self._stopped = False
        #: §5 dispatches submitted / completed. The gap is the queue depth, and
        #: it is the only observable of a wedged worker (see :meth:`health_tick`).
        self._submitted = 0
        self._completed = 0
        #: Set while the queue-depth warning has been said for this streak.
        self._queue_warned = False
        #: The §4.3 ``warnings`` the node last reported, so a standing
        #: persistence failure is said once rather than once per attach (see
        #: :meth:`_report_node_warnings`). Survives a reattach, a reconnect and a
        #: node restart on purpose; emptied only when the report is empty or
        #: export is switched off (:meth:`exports_changed`).
        self._node_warnings: frozenset = frozenset()
        #: The last drift set reported, for the same reason — see
        #: :meth:`_on_drift_detected`.
        self._drift_reported: frozenset = frozenset()
        #: Consecutive ``get_status`` poll FAILURES while still ``attached``
        #: (issue #286 review finding 2) — a wedged node's socket can stay up
        #: while every poll times out, which ``_disconnect_ticks`` (attach
        #: state, not poll outcome) never sees. Reset on a successful poll.
        self._poll_fail_ticks = 0
        #: ISO 8601 expiry of the commissioning window the pairing menu opened,
        #: or ``None``. Held here rather than re-read from the node because the
        #: PRD §5.5 config readout is a dialog-open, and a dialog must not block
        #: on a WS round trip. Cleared by the §5 ``window_closed`` event, which
        #: fires on expiry AND on a commissioner completing.
        self.window_expires_at: Optional[str] = None
        #: The fabric set as of the last §5 ``fabrics_changed`` (or attach), for
        #: the same readout. ``None`` means "nothing has told us yet", which the
        #: readout must not render as "no ecosystems are paired".
        self.fabrics: Optional[list] = None
        #: Issue #293 — the observed-clamp physical CT bounds learner. One
        #: per bridge, not per export (it is looked up by device id
        #: internally); constructed here, not lazily, so `device_updated`/
        #: `_push_commanded` never have to guard against it being absent.
        #: `self.upsert` is the republish seam — a bound method reference is
        #: safe to take here even though `upsert` is defined later in this
        #: class body, because attribute lookup on `self` happens at CALL
        #: time, not at this assignment.
        self._ct_learner = ct_learner.CTBoundsLearner(self._store, self._logger, self.upsert)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def active(self) -> bool:
        """True while a client exists (whether or not it is connected)."""
        return self.client is not None

    @property
    def enabled(self) -> bool:
        """PRD §5.5's wholesale export switch, as the config readout reads it."""
        return self._export_enabled()

    @property
    def ct_learner(self) -> ct_learner.CTBoundsLearner:
        """The bridge's own bound-scoped learner (issue #293's calibration
        action, ``ct_calibration.CTCalibrationEngine``, needs it to persist
        what a sweep measures through the SAME adoption path passive
        evidence uses). A read-only accessor rather than reaching for the
        underscored attribute directly: this is the one place outside this
        class permitted to touch the learner, and a property makes that an
        explicit, documented seam instead of a convention nobody enforces.
        """
        return self._ct_learner

    def start(self) -> None:
        """Create and run the client. Idempotent.

        **Refuses while an un-export is in flight.** ``_replace_all_then_stop``
        sets ``self.client = None`` the instant it fires, so a user who empties
        the allow-list and immediately re-adds a device would otherwise build a
        second client on top of a socket the first one is still using to say
        "remove everything" — and then race it. The un-export's ``finally``
        picks the request back up, so the start is deferred, never dropped.
        """
        if self._un_exporting:
            self._start_after_un_export = True
            self._logger.debug(
                "Matter bridge: start deferred until the in-flight un-export finishes")
            return
        if self.client is not None:
            if self._stopped_by_user:
                # The user stopped the node from the menu while the client kept
                # retrying; the next export is what the menu promises restarts it.
                self._ensure_agent()
            return
        if not self._export_enabled():
            # Not an error and not a latch: the user has turned export off in
            # Configure…, and every caller of start() is a path that would
            # ordinarily bring it up. Saying so once per attempt at debug is
            # enough — the config dialog's own readout is where this belongs.
            self._logger.debug("Matter bridge: export is switched off in Configure…; "
                               "not connecting to the bridge node")
            return
        # The agent BEFORE the client, and deliberately not conditional on it
        # having worked: a bridge that will not start is an export outage, and
        # the client's own unreachable path is what reports it with the node's
        # error log attached. Refusing to build the client here would replace one
        # diagnosis with none.
        self._ensure_agent()
        self.client = self._client_factory(
            self._logger, self._prefs_getter(),
            plugin_version=self._plugin_version,
            endpoint_provider=self.endpoint_specs,
            replace_all_provider=self._pending_replace_all,
            export_count_provider=self._declared_export_count,
            on_command=self.on_command,
            on_attached=self._on_attached,
            on_attach_refused=self._on_attach_refused,
            on_version_skew=self._on_version_skew,
            on_drift_detected=self._on_drift_detected,
            on_fabrics_changed=self._health._on_fabrics_changed,  # pylint: disable=protected-access
            on_commissioned=self._on_commissioned,
            on_decommissioned=self._on_decommissioned,
            on_window_closed=self._on_window_closed,
            on_repeated_failure=self._on_unreachable,
            outage_expected=self._restart_expected,
        )
        self._unreachable_reported = False
        self._disconnect_ticks = 0
        # A new client is a new outage history: the halt/recovery/refusal
        # latches must not carry over, or a client swapped in by
        # revive_after_install (#154) that halts AGAIN — the reinstall did not
        # actually fix the skew — re-halts in silence, with the watchdog's
        # standing "nothing is being exported" line suppressed by the OLD
        # client's report. _on_attached also resets these on success;
        # this is the failure-path reset.
        self._halted_reported = False
        self._recovery_reported = False
        self._refusal_reported = None
        self._bridge_drift_reported = False
        self._fire(self.client.run(), "bridge client run loop",
                   lost="nothing will be exported until the plugin is reloaded")
        self._logger.info(
            "Matter bridge: connecting to the bridge node (%d device(s) exported)",
            len(self._store))

    def stop(self, timeout: float = 4.0) -> None:
        """Close the client. Idempotent; never raises at shutdown."""
        # #340 review: the window belongs to the client being closed here. Left
        # standing it outlives it — switch export off mid-install and back on
        # 20s later, and `start()` wires a BRAND-NEW client to a seam that still
        # says True, so its first genuine failures are demoted and its first
        # `_on_unreachable` announces a restart nobody ordered any more.
        self.cancel_expected_restart()
        self._stopped = True
        self._forget_failure_snapshot()
        client, self.client = self.client, None
        executor, self._executor = self._executor, None
        if executor is not None:
            dropped = max(0, self._submitted - self._completed)
            if dropped:
                # These reached the plugin and never reached Indigo. The
                # ecosystem applied every one of them optimistically, so this
                # is the count of tiles now showing something the house is not
                # doing — and nothing retries a §5 command.
                self._logger.warning(
                    "Matter bridge: shutting down with %d ecosystem command(s) still queued or "
                    "in flight — they will NOT be applied, and paired ecosystems already show "
                    "them as done.", dropped)
            # Not `wait=True`: a dispatch blocked on a wedged IndigoServer would
            # hold plugin shutdown open, and the command it is running has
            # already been reported to the ecosystem either way.
            # `cancel_futures` so the ones that have not STARTED are dropped
            # rather than run against a plugin that is already tearing down.
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                # Injected doubles need not take the 3.9+ keyword.
                executor.shutdown(wait=False)
        if client is None:
            return
        try:
            self._runtime.submit(client.close()).result(timeout=timeout)
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.debug("bridge client close error: %s", exc)

    def retry_now(self) -> bool:
        """Cut the client's reconnect backoff short (issue #135).

        Pokes the live client, if there is one, and returns whether the poke
        actually landed. ``False`` while nothing is exported (XG5, no client to
        poke) or while the client itself declines (not running, closing, or
        halted — see :meth:`ws_json_client.WsJsonClient.retry_now`).
        Safe to call from the ``threading.Thread`` the npm install runs on.

        **Local capture, not ``self.client`` re-read.** :meth:`stop` and
        :meth:`_stop_soon` can null ``self.client`` from the loop thread at any
        point, including between a None-check and a call made against it — this
        runs on the install thread, so that is a genuine race, not a
        theoretical one. Capturing once and working from the local avoids an
        ``AttributeError`` (`.retry_now()` on `None`) that would otherwise reach
        the install thread and print a wrong "install failed" message for a
        poke that simply lost a race with an unrelated shutdown.
        """
        client = self.client
        if client is None:
            return False
        return client.retry_now()

    def revive_after_install(self) -> bool:
        """Replace a client halted on version skew, after a bridge reinstall (#154).

        ``TERMINAL_ATTACH_ERRORS[ERR_VERSION_MISMATCH]``'s remedy names
        *Install/update the Matter bridge* — which is what just ran — but a
        version-skew halt is fail-closed
        (``bridge_client.ClientHalted``) and nothing else in this engine revives
        a halted client: :meth:`ws_json_client.WsJsonClient.resume` only clears
        the latch and the caller must start a fresh ``run()`` task, and :meth:`start` no-ops while ``self.client is not
        None`` regardless of its state. So the prescribed remedy used to leave
        the user stuck until a full plugin reload — this is the seam that fixes
        that.

        Why it replaces the client instead of calling
        :meth:`ws_json_client.WsJsonClient.resume_and_run` (what matter-server
        does): :meth:`start` rebuilds the client with every bridge callback and
        provider wired afresh, and is the path the empty→non-empty transition
        already exercises.

        Returns ``False`` (no-op) unless the live client is halted for a reason
        in :data:`REVIVABLE_HALT_REASONS`. When it is: drop the halted client,
        close its socket, and call :meth:`start` — the same path the
        empty→non-empty transition uses, which rebuilds a fresh client with
        every callback wired. ``_un_exporting``/``_export_enabled`` need no
        handling here; :meth:`start` already accounts for both.

        **Thread-safety.** Called from the ``threading.Thread`` the npm install
        runs on, exactly like :meth:`retry_now`. The guard is read from a LOCAL
        capture rather than a second ``self.client`` lookup, for the same
        reason :meth:`retry_now` gives: :meth:`stop`/:meth:`_stop_soon` can null
        ``self.client`` from the loop thread at any point. That still leaves one
        TOCTOU, same shape as :meth:`retry_now`'s: between the guard read below
        and the capture-and-null two lines later, a concurrent :meth:`stop`
        could take the client first. If it wins, the drop-and-close here is
        harmless (closing an already-closing client is idempotent) and the
        :meth:`start` that follows is the same no-op :meth:`exports_changed`
        already tolerates for a stop landing mid-transition.
        """
        client = self.client
        if client is None or not client.halted or client.halted_reason not in REVIVABLE_HALT_REASONS:
            return False
        # Null exactly the object the guard checked — NOT a fresh self.client
        # read: a stop() (or stop+start) racing in between would make a
        # re-read hand back None (the log line below would raise on the
        # install thread) or a healthy successor this must not drop.
        if self.client is client:
            self.client = None
        self._logger.info(
            "Matter bridge: the bridge node was reinstalled/updated — replacing the halted "
            "connection (%s) with a fresh one", client.halted_reason)
        try:
            self._runtime.submit(client.close()).result(timeout=4.0)
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.debug("bridge client close error during revival: %s", exc)
        self.start()
        return True

    def _stop_soon(self, why: str) -> None:
        """Drop the client without waiting — safe to call ON the loop thread.

        :meth:`stop` blocks on the close future, which from the loop thread is a
        self-deadlock: the coroutine it is waiting for can only run on the
        thread that is waiting. The one caller that needs this is
        :meth:`_on_attached`, which runs inside the client's own handshake.
        """
        client, self.client = self.client, None
        self._forget_failure_snapshot()
        if client is not None:
            self._fire(client.close(), why)

    def exports_changed(self) -> None:
        """The allow-list changed — start or stop the client to match (XG5).

        Called by every path that mutates the store. Incremental endpoint
        updates are the caller's job (:meth:`upsert`/:meth:`remove`); this is
        only the empty↔non-empty transition.
        """
        self._skipped.clear()
        count = len(self._store)
        # Captured BEFORE it is overwritten: the un-export below has to size its
        # deadline over what the node is about to remove, and the store that
        # would have told it is already empty by the time we get here.
        removing, self._last_export_count = self._last_export_count, count
        if not self._export_enabled():
            # PRD §5.5's switch, and the ONE branch that must not un-export. See
            # PREF_EXPORT_ENABLED: off is "stop updating the accessories", not
            # "delete them from every ecosystem". Drop the socket and stop the
            # agent; the endpoints, the pairings and the allow-list all stand.
            # Switching export off ends the session for the node-warning latch (#248):
            # whatever is still wrong when it is switched back on is said again.
            self._node_warnings = frozenset()
            if self.client is not None:
                self._logger.info("Matter bridge: export is switched off — disconnecting from the "
                                  "bridge node. Exported accessories are LEFT paired and will show "
                                  "as unavailable until export is switched back on.")
                self.stop()
                self._stopped = False   # a config change is not a shutdown
                self._health._mark_health_unknown()  # pylint: disable=protected-access
            self._stop_agent()
            return
        if count:
            self.start()
        elif self.client is not None:
            # PRD §7 "allow-list emptied": endpoints go, pairings stay. The node
            # needs the §3.1 opt-in for that, so it is a deliberate attach
            # rather than a disconnect — and only THEN do we close.
            self._replace_all_then_stop(removing)
        elif self._pending_replace_all():
            # Nothing is exported and there is no client — but the node is still
            # holding accessories from a previous session whose un-export never
            # landed. XG5 says no client while nothing is exported; this is the
            # one exception, and it lasts exactly one successful attach.
            self._logger.info(
                "Matter bridge: reconnecting to finish an un-export that did not complete "
                "earlier (%d accessory record(s) still owed removal)",
                self._pending_replace_all())
            self.start()

    def _export_enabled(self) -> bool:
        """PRD §5.5's wholesale switch. Absent, blank or unparseable means ON.

        Only an explicit, recognisable negative turns export off. Indigo
        checkboxes arrive as real bools once saved but as ``"true"``/``"false"``
        strings from other write paths, and ``bool("false")`` is ``True`` — so a
        string is parsed strictly and anything else falls back to *enabled*.
        Failing open is the right direction here and the opposite of the
        controller's attestation flag (``server_process._pref_flag``, which fails
        closed): the harm of misreading this one is un-running a working export
        for every user whose prefs predate the key.
        """
        raw = self._prefs_getter().get(PREF_EXPORT_ENABLED)
        if raw is None:
            # Absent, or present-and-null. `.get(key, True)` covers only the
            # first, and a null is what a hand-edited .indiPref or a partial
            # restore leaves behind — reading it as "off" would un-run the
            # export of anyone whose prefs file has been through either.
            return True
        if isinstance(raw, str):
            return raw.strip().lower() not in ("false", "no", "off", "0")
        return bool(raw)

    # ------------------------------------------------------------------
    # The bridge LaunchAgent (PRD §4.2 / XG5 / XAC1)
    # ------------------------------------------------------------------
    def _ensure_agent(self) -> None:
        """Bring the bridge agent up, if there is one injected. Never raises.

        Contained here rather than at the seam's implementation because the
        caller is an Indigo callback: a launchd fault, a full disk, a missing
        node — none of them may escape into ``deviceDeleted`` or a menu handler.
        The consequence of failing is an export outage, which the client's
        unreachable path already reports with the node's own error log attached.
        """
        self._clear_stopped_by_user()   # about to start it: failures are real again (#342)
        if self._agent_start is None:
            return
        # Latched BEFORE the attempt: a start that raised may still have written
        # a plist and bootstrapped a job, so "we have not touched launchd" would
        # be a claim we cannot make afterwards — and the stop that would clear it
        # up is the thing this flag gates.
        self._agent_started = True
        try:
            self._agent_start()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.error(
                "Matter bridge: could not start the bridge node's LaunchAgent (%s). Indigo "
                "devices and inbound Matter control are unaffected; exported accessories will "
                "not be reachable until this is fixed.", exc)
            self._logger.exception(exc)

    def _stop_agent(self) -> None:
        """Take the bridge agent down. Never raises; same containment reasoning.

        Called only once there is genuinely nothing to serve — the allow-list is
        empty AND the un-export has landed, or export has been switched off. The
        pairings live in the node's storage dir, which stopping does not touch
        (PRD §5.4: a plugin reload must never un-pair anyone).
        """
        if self._agent_stop is None or not self._agent_started:
            # ⊗ XAC1. Nothing this plugin session started, nothing it stops: a
            # bootout issued by a plugin that never brought the agent up would
            # take down a bridge the *user* started by hand, and would run on
            # every reload of an install that has never exported anything.
            return
        self._agent_started = False
        try:
            self._agent_stop()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.warning(
                "Matter bridge: could not stop the bridge node's LaunchAgent (%s). It will keep "
                "running with nothing to export, which is harmless — pairings are untouched.", exc)

    async def _stop_agent_off_loop(self) -> None:
        """:meth:`_stop_agent` from a loop-thread caller, without blocking the loop."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._stop_agent)

    def note_agent_stopped(self) -> None:
        """Clear the XAC1 latch: something outside this engine stopped the agent.

        The latch means "this plugin session brought the agent up and is
        therefore entitled to take it down". A user who stops the bridge from the
        menu has made that false, and leaving it set would have the next
        empty-transition bootout a job the *user* may have started again by hand
        — the exact thing the latch exists to prevent.

        Also latches "stopped by the user" (#342): the outage that follows is one
        the user ordered, so it is not reported as a failure. See
        :meth:`_restart_expected` and :meth:`_on_unreachable`.
        """
        self._agent_started = False
        self._stopped_by_user = True
        self._stopped_notice_shown = False

    def note_agent_stop_failed(self) -> None:
        """The menu's stop did not take: the node is not stopped, so drop the latch.

        :meth:`note_agent_stopped` is called BEFORE the stop (the socket drops
        during it, and that drop must already be "expected"), so a stop that then
        fails has to undo it or a later genuine crash is reported as "stopped from
        the menu". ``_agent_started`` is deliberately NOT restored: the stop menu
        already reports that nothing retries a failed stop, and that is the state
        this latch has always described.
        """
        self._clear_stopped_by_user()

    def _clear_stopped_by_user(self) -> None:
        """Drop the "stopped by the user" latch (#342); the ONE place it is cleared.

        Also zeroes ``_disconnect_ticks``: it keeps counting while latched, and the
        "still not attached after ~1 min" warning tests ``==``, so a count left past
        the threshold would lose that warning for good once reporting resumes.
        """
        if self._stopped_by_user:
            self._stopped_by_user = False
            self._disconnect_ticks = 0

    def _pending_replace_all(self) -> int:
        """**How many** endpoints an un-export still owes the node (XAC7).

        This is :class:`bridge_client.BridgeClient`'s ``replace_all_provider``,
        read on every (re)connect, and it answers the DEBT question and nothing
        else: how much un-export is there that the node has not been told about?

        **A count, not a flag, and the difference is a real outage.** The client
        feeds this answer to :func:`bridge_client.attach_timeout_for` to size the
        discharge attach's deadline, because the node paces bulk removals ~100ms
        apart (§3.3) and the discharge attach sends *nothing* while removing
        *everything* — so its own ``len(specs)`` is exactly the wrong number. A
        wrapper here used to return ``bool``, and ``int(True) == 1`` sailed
        silently through the client's ``int()``: every discharge got the 8s
        floor, an 80-accessory un-export timed out mid-reconcile, the socket was
        torn down and retried, forever, with the accessories still in every
        ecosystem — the precise regression the deadline formula exists to stop.
        It also made the client's two "un-export of %d accessory record(s)" log
        lines say 1, whatever the truth was.

        It is still truth-tested in two places (here and in the client), which a
        count supports perfectly well: 0 debts is falsy.

        **The debt is never ANDed with an empty allow-list, and that used to
        produce a permanent halt.** The reasoning was that a re-populated
        allow-list supersedes the debt — but the two are not alternatives, they
        compose. Empty the list while the node is down (debt = 5), then export
        one different device: the next attach carries ``[B]``, so the AND said
        "no intent needed", and the node's §3.1 guard saw five removals against
        zero survivors, refused with ``mass_removal_refused``, and the client
        HALTED — forever, with a message telling the user to check an allow-list
        that was not the problem. Carrying the intent whenever a debt exists
        costs nothing in the ordinary case: the node's guard only fires when the
        result would be empty, so a legitimate non-empty attach is unaffected.

        A prefs value that is not a number is 0 **and says so**: the debt is the
        only thing that makes an un-export recoverable at all, so silently
        reading it as "nothing owed" is how every exported accessory is stranded
        in every paired ecosystem with nothing left anywhere that knows it.
        """
        raw = self._prefs_getter().get(PREF_PENDING_REPLACE_ALL)
        try:
            return int(raw or 0)
        except (TypeError, ValueError) as exc:
            self._logger.warning(
                "Matter bridge: the outstanding un-export count in prefs is unreadable (%r: %s) — "
                "treating it as nothing owed. If accessories from a previous session are still "
                "showing in a paired ecosystem, re-export one device and remove it again to "
                "re-record the removal.", raw, exc)
            return 0

    def _record_pending_replace_all(self, removing: int) -> None:
        """Record an un-export attempt — **accumulating**, never clearing.

        Written to prefs rather than held in memory because the failure it
        covers is precisely the one that outlives the process: the node is down
        or the plugin is reloading, the attach never lands, and every accessory
        stays in every paired ecosystem forever with nothing left anywhere that
        knows it should not (XAC7).

        **It takes the larger of the old debt and the new one, and it never
        writes 0.** Overwriting was wrong in both directions, and the second one
        destroyed the record outright:

        * *Under-sizing.* A debt of 80 sits unpaid because the node is down. The
          user exports one device and removes it again; this was called with 1
          and the pref became 1. The node still holds 81 records, so the
          discharge attach still has to remove 81 — but its deadline was sized
          for 1, which is the 8s floor, so it times out mid-reconcile and
          retries forever. The count is what buys the deadline (§3.3 pacing),
          so it has to describe everything the node might still be holding.
        * *Erasure.* ``exports_changed`` reconnects with no exports purely to
          discharge a debt, which sets ``_last_export_count`` to 0 — so the very
          next empty↔empty transition arrived here with ``removing == 0`` and
          POPPED a debt of 5 that nothing had discharged. If the attach then
          failed, the only surviving record that five accessories should be gone
          was gone with it, and no later attach would ever carry the intent.

        Clearing is therefore a separate, deliberate act with a separate name —
        :meth:`_clear_pending_replace_all` — reached only from the two places
        that have watched an attach *carrying the intent* succeed.
        """
        owed = max(self._pending_replace_all(), int(removing))
        if owed <= 0:
            return
        try:
            self._prefs_getter()[PREF_PENDING_REPLACE_ALL] = owed
            if self._save_prefs is not None:
                self._save_prefs()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.warning(
                "Matter bridge: could not record that the un-export is outstanding (%s). "
                "If it does not complete now, exported accessories may linger.", exc)

    def _clear_pending_replace_all(self) -> None:
        """The debt has been paid — an attach that CARRIED the intent landed.

        Split from :meth:`_record_pending_replace_all` so that clearing can only
        ever be the answer to a discharge somebody watched happen, rather than a
        side effect of passing 0 to a recorder (see there for what that cost).

        **"Landed" means the node reported no ``remove``-stage failure** (#379). Since
        bridge-node 0.19.0 an attach that could not close an accessory still SUCCEEDS and
        lists it in ``failedEndpoints``; both callers therefore check
        :meth:`_removal_verdict` first and leave the debt alone when it names a failed removal OR
        cannot confirm there was none (unreadable or unknown-stage entries), because such an
        accessory may still be published in every ecosystem. An older node never gets there:
        it fails the whole attach, which already left the debt in place.
        """
        try:
            # `indigo.Dict` has no `pop` (issue #366): test-and-delete instead.
            prefs = self._prefs_getter()
            if PREF_PENDING_REPLACE_ALL in prefs:
                del prefs[PREF_PENDING_REPLACE_ALL]
            if self._save_prefs is not None:
                self._save_prefs()
        except Exception as exc:  # pylint: disable=broad-except
            # The opposite direction from a failed record, and the message used
            # to be the same one — which described a risk that no longer exists.
            # What a failed CLEAR means is that the debt is still on disk after
            # it has been paid, so the next attach will carry `replace_all`
            # again for an un-export that already happened.
            self._logger.warning(
                "Matter bridge: the un-export completed but the outstanding-work flag could "
                "not be cleared (%s). A later reconnect may repeat the removal request; "
                "nothing extra is removed by it.", exc)

    def _replace_all_then_stop(self, removing: int) -> None:
        """Un-export everything with the §3.1 intent, then drop the client.

        The attach and the close are one coroutine rather than two awaited
        steps, for two reasons: closing the socket before the attach is written
        would lose the un-export entirely, and *waiting* for the attach would
        block whichever Indigo thread emptied the list — which can be the
        device-delete callback, not just a menu click.

        ``removing`` is the size of the allow-list *before* it was emptied, and
        it — not the empty list being sent — is what the deadline is built from.
        The node answers an attach only after its ~100ms-paced removals (§3.3),
        so this one request costs `0.1s × every endpoint it holds`. Letting the
        client default from ``len([])`` gave it the 8s floor, which a set of
        much over 60 blows straight through: the attach "fails" on a timeout
        while the node is still working, the user is told accessories "may
        linger", and then ``close()`` pulls the socket out mid-reconcile — the
        one outcome the warning was describing. The count is an upper bound (a
        skipped export was never sent, so is not there to remove), which is the
        safe direction for a deadline.
        """
        client = self.client
        if client is None:
            return
        self.client = None                 # inert immediately; the close is in flight
        self._forget_failure_snapshot()
        self._un_exporting = True
        self._pushed.clear()
        # Recorded BEFORE the attempt, not after a failure: the ways this does
        # not land include the plugin being reloaded and the Mac losing power
        # mid-attach, and neither of those reaches an `except`.
        self._record_pending_replace_all(removing)
        self._logger.info("Matter bridge: allow-list is now empty — removing every "
                          "exported accessory (pairings are kept)")

        async def _un_export() -> None:
            try:
                # Sized over everything the node may be holding, which after an
                # earlier failed un-export is more than this one emptied.
                status = await client.attach([], replace_all=True,
                                             timeout=attach_timeout_for(self._pending_replace_all()))
                # Name the failed accessories BEFORE the client closes, whatever the verdict.
                self._apply_export_failures(status)
                self._report_node_warnings(status)
                stuck, unconfirmable = self._removal_verdict(status)
                if stuck or unconfirmable:
                    # #379: answered, but not finished — see `_on_attached`. The client is
                    # closed below regardless (nothing is exported, so nothing keeps it), but
                    # the debt must survive to be tried again at the next attach.
                    self._logger.warning(
                        "Matter bridge: the un-export is NOT finished — %s. It is recorded and "
                        "tried again at the next attach (the next time you export a device, or "
                        "when the plugin next starts up).",
                        self._un_export_stuck_text(stuck, unconfirmable))
                else:
                    self._clear_pending_replace_all()
            except Exception as exc:  # pylint: disable=broad-except
                self._logger.warning(
                    "Matter bridge: could not tell the bridge node the export list is empty "
                    "(%s). Accessories will LINGER in paired ecosystems until this is finished. "
                    "It is recorded and will be finished automatically the next time the plugin "
                    "connects to the node — which is when you next export a device, or when the "
                    "plugin next starts up. Nothing happens before then; there is no retry loop.",
                    exc)
            finally:
                # The socket must be released whatever happened above —
                # including a CancelledError at shutdown, which is a
                # BaseException and so walks straight past the handler.
                await client.close()
                self._un_exporting = False
                if self._start_after_un_export:
                    self._start_after_un_export = False
                    self.start()
                else:
                    # **After** the un-export, never before it (XG5's other
                    # half). Stopping the agent first would take the node down
                    # with the removal request still unsent, and the debt in
                    # prefs would then have to reach a node the plugin has just
                    # switched off — which is only recoverable by exporting
                    # something again. Off the loop, because launchctl is
                    # subprocess I/O and this coroutine shares its loop with the
                    # inbound matter-server client.
                    #
                    # Deliberately runs even when the attach FAILED: the socket
                    # is closed either way, the allow-list is empty either way,
                    # and the debt is what carries the un-export forward — it
                    # survives in prefs and is discharged the next time anything
                    # brings the client back up.
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, self._stop_agent)

        if not self._fire(_un_export(), "un-exporting everything",
                          lost="exported accessories will linger in paired ecosystems"):
            # The coroutine that would have cleared this never ran. Left set,
            # `_un_exporting` gates `start()` for the life of the plugin — so a
            # user who re-adds a device gets a permanently inert bridge on top
            # of an un-export that also did not happen. The debt in prefs is
            # what makes the un-export recoverable; this must not block it.
            self._un_exporting = False
            if self._start_after_un_export:
                self._start_after_un_export = False
                self.start()

    # ------------------------------------------------------------------
    # The endpoint provider (§3.1 attach reconcile source)
    # ------------------------------------------------------------------
    def endpoint_specs(self) -> list:
        """Build the desired endpoint set from the allow-list, re-classified.

        Read fresh on every (re)connect, never cached: ``attach`` is a full
        reconcile and the allow-list may have changed while the socket was down.

        **Blocking, and called off the loop on purpose.** Each entry costs one
        synchronous ``indigo.devices[id]`` IPC copy, so a 60-device allow-list
        is 60 round trips to IndigoServer. ``bridge_client._attach`` runs this
        in an executor for that reason — the loop it would otherwise occupy is
        shared with the inbound matter-server client, and a slow Indigo server
        would stall live Matter device updates behind an export reconcile.

        **A device Indigo failed to answer for (after one re-read) is left out of this list but is
        NOT treated as deleted** (#379 review): nothing is queued for permanent removal. But the
        node's reconcile withdraws every live accessory missing from an attach's list, so a list
        that goes into a full re-sync WITHOUT that device withdraws its accessory until the next
        attach. :meth:`endpoint_specs_checked` returns whether the list was incomplete, for the
        caller that can refuse to send it (:meth:`reattach`).
        """
        declared, specs, failed_lookups = self._build_specs()
        # Said only on a path that really SENDS this list (the handshake / rebuild provider).
        self._warn_if_wholly_unbridgeable(declared, specs, failed_lookups)
        return specs

    def endpoint_specs_checked(self) -> tuple:
        """The same build, plus whether a device was left out because Indigo failed to answer:
        ``(specs, incomplete)``. A return value, not an attribute, so two builds running at once
        (the handshake's executor, a migrate) cannot read each other's answer. It does NOT warn
        that nothing can be bridged: its caller (:meth:`reattach`) may refuse to send."""
        _declared, specs, failed_lookups = self._build_specs()
        return specs, bool(failed_lookups)

    def _build_specs(self) -> tuple:
        """``(declared count, specs, ids whose Indigo lookup failed)``."""
        entries = self._store.all()
        specs = []
        failed_lookups: list = []
        for entry in entries:
            spec = self._spec_for(entry, failed_lookups)
            if spec is not None:
                specs.append(spec)
        return len(entries), specs, failed_lookups

    def reattach(self) -> bool:
        """Full mid-session §3.1 ``attach`` — the #246 migrate nudge.

        A migrate (``export_recovery_menu_mixin.ExportRecoveryMenuMixin.menuMigrateExport``)
        retargets the allow-list, but §3.1's reconcile is what a *rekey* is —
        the store write alone means nothing to the node until an attach
        carries it (ADR-0011). This is that attach, callable outside the
        handshake.

        **Blocks the caller, unlike every other nudge here.** ``upsert``/
        ``replace``/the un-export path are all fire-and-forget (:meth:`_fire`):
        their outcome is either self-healing at the next attach or, for the
        un-export, tracked as a debt. A migrate has neither backstop — its
        confirmation WARNING (#246 design §3.2 step 8) claims no ecosystem saw
        a change, and that is only true once this attach has actually landed —
        so the caller needs a real told/not-told answer before it can decide
        which message to show, the same reason
        ``ExportRecoveryMenuMixin.menuRebuildEndpointMap`` blocks on
        ``rebuild_endpoint_map()`` rather than firing it.

        **Routes the result through ``_on_attached`` explicitly, like
        ``BridgeClient.rebuild_endpoint_map`` does after ITS re-attach.**
        ``client.attach()`` sets ``client.status``/``client.attached`` itself,
        but — checked against the handshake path (``bridge_client._handshake``)
        — does NOT call ``_on_attached`` on a mid-session call; only the
        handshake and the post-rebuild re-attach do that. Skipping this call
        would mean a migrate lands on the wire but the fabric/warning readouts
        and the outage latches never hear about it.

        **A ``True`` return means the node ANSWERED, not that every device landed** (#379,
        bridge-node 0.19.0): the reconcile attempts every device and reports the ones it could
        not apply in ``failedEndpoints``. This method routes that list through
        :meth:`_apply_export_failures`, so a failure is logged and recorded, but the caller that
        is about to tell the user something succeeded must ask :meth:`failures_for` about the
        device(s) it cares about first (``menuMigrateExport`` does).

        Requires an attached client — the caller
        (``menuMigrateExport`` step 2) has already verified one via
        ``ExportRecoveryMenuMixin._recovery_client(require_attached=True)``.

        **Three failure classes, three honest messages (issue #246 review
        finding 2).** A single broad ``except`` used to give every one of them
        the SAME "the bridge node catches up at the next reconnect/attach,
        which happens on its own" sentence — true only for the first:

        * :class:`ConnectionError` — the socket is gone. This IS the
          self-heals-on-its-own case: the next reconnect's handshake attach
          carries the same specs.
        * :class:`bridge_protocol.BridgeProtocolError` — a REFUSAL on a
          healthy socket. Nothing is reconnecting to retry this; the migrate
          stays unapplied until the cause is fixed and re-run (or the plugin
          reconnects some other way).
        * :class:`TimeoutError` — either the inner ``asyncio.wait_for`` deadline
          or the outer :meth:`concurrent.futures.Future.result` one; since
          Python 3.11 ``asyncio.TimeoutError``/``concurrent.futures.TimeoutError``
          are BOTH aliases of the builtin, so one ``except`` catches either.
          The attach MAY have landed late. It stringifies to ``""``
          (``ws_json_client._request_frame`` raises the bare ``asyncio.wait_for``
          timeout, unlike its ``_handshake_request`` sibling), so the message
          is built from the deadline, not from ``str(exc)``. Returns ``False``
          regardless — the dialog's "saved, but not told" degradation is the
          honest one; racing a late result back through :meth:`_on_attached`
          is out of scope.
        """
        client = self.client
        if client is None:
            # The dialog's own error says "see Event Log" (export_recovery_menu_mixin's
            # "Saved, but the bridge node was not told") — this is that line,
            # for the mid-dialog-disconnect race that reaches here with no
            # client left to nudge at all.
            self._logger.warning(
                "Matter bridge: migrate reattach requested but there is no bridge client to "
                "attach to — the export list WAS saved; it applies at the next connection.")
            return False
        specs, incomplete = self.endpoint_specs_checked()
        if incomplete:
            # A full re-sync with a device missing withdraws its accessory (and it has no
            # failedEndpoints entry, so nothing would retry it). Not sent.
            self._logger.error(
                "Matter bridge: migrate reattach NOT SENT — Indigo could not be read for one or "
                "more exported devices (named above), and a full re-sync without them would "
                "withdraw their accessories from your ecosystems. The export list WAS saved, but the "
                "bridge node was NOT told and no reconnect is coming on its own: until then the "
                "migrated accessory stays driven by the old device and is not updated. Reload the "
                "plugin once Indigo is answering to apply it.")
            return False
        timeout = attach_timeout_for(len(specs))
        outer_timeout = timeout + REATTACH_RESULT_HEADROOM
        self._reattaching = True
        try:
            status = self._runtime.submit(
                client.attach(specs, timeout=timeout)).result(timeout=outer_timeout)
        except ConnectionError as exc:
            self._logger.error(
                "Matter bridge: migrate reattach FAILED — %s. The export list WAS saved; the "
                "bridge node catches up at the next reconnect/attach, which happens on its own.",
                exc)
            return False
        except bridge_protocol.BridgeProtocolError as exc:
            self._logger.error(
                "Matter bridge: migrate reattach REFUSED by the bridge node (%s: %s). The "
                "export list WAS saved, but no reconnect is coming to apply it — the migrate "
                "stays UNAPPLIED until the cause is fixed and the migrate is re-run (or the "
                "plugin reconnects).", exc.code, exc.details)
            return False
        except TimeoutError:
            # Stringifies to "" (see docstring) — the message is built from
            # the deadline, never from str(exc).
            self._logger.error(
                "Matter bridge: migrate reattach TIMED OUT waiting %.0fs for the bridge node's "
                "answer. The attach may or may not have applied — re-open the dialog or check "
                "the bridge status before assuming either way.", outer_timeout)
            return False
        except Exception as exc:  # pylint: disable=broad-except  # genuinely unforeseen — none of the three above
            self._logger.error(
                "Matter bridge: migrate reattach FAILED with an unexpected error — %s. The "
                "export list WAS saved; whether the bridge node has it is unknown — check the "
                "bridge status before assuming either way.", exc)
            self._logger.exception(exc)
            return False
        finally:
            self._reattaching = False
        self._on_attached(status, carried_replace_all=False)
        return True

    def _warn_if_wholly_unbridgeable(self, declared: int, specs: list,
                                     failed_lookups: Optional[list] = None) -> None:
        """Say the thing a warning-per-device does not say.

        Every entry being skipped is not just N independent skips: it means the
        desired set is EMPTY while the allow-list is not, which since issue #141
        is the state that makes the node — now holding its restored endpoint set
        — remove every accessory it has (``bridge_client._replace_all``, which is
        also what stops this halting the client outright). The user has to hear
        that whole sentence, and to hear it *with the devices named*, because
        :meth:`_skip`'s own latch means the per-device lines are not re-printed
        on the reconnect where the removal actually happens.

        Latched on the set of reasons, exactly as :meth:`_skip` is and for the
        same reason: the provider runs once per (re)connect, so an un-latched
        line would turn one permanently broken device into a warning per
        reconnect. A resolved state clears the latch, so a recurrence is news.
        """
        if specs or declared <= 0:
            self._wholly_unbridgeable = ""
            return
        unreadable = {device_id: "Indigo could not be read for it" for device_id in (failed_lookups or ())}
        reasons = "; ".join(f"{device_id}: {why}" for device_id, why in
                            sorted({**self._skipped, **unreadable}.items()))
        if self._wholly_unbridgeable == reasons:
            return
        self._wholly_unbridgeable = reasons
        if failed_lookups:
            self._logger.warning(
                "Matter bridge: Indigo could not be read for %d of the %d device(s) in the export "
                "list (%s), and none of the others can be bridged, so the list sent to the bridge "
                "node is empty. The devices and the export list are fine: their accessories are "
                "withdrawn from paired ecosystems until the next successful reconnect restores "
                "them.", len(failed_lookups), declared, reasons)
            return
        self._logger.warning(
            "Matter bridge: NONE of the %d device(s) in the export list can be bridged right "
            "now — %s. Every exported accessory is being removed from paired ecosystems until "
            "this is fixed; their endpoint numbers are kept, so putting the devices right "
            "brings the same accessories back rather than new ones.",
            declared, reasons,
        )

    def _declared_export_count(self) -> int:
        """How many entries the allow-list DECLARES, before classification.

        The client's ``export_count_provider``. It is deliberately the store's
        own length and not ``len(self.endpoint_specs())``: the whole question it
        answers is what the user asked for, so that the client can tell an empty
        allow-list ("export nothing", and XG5 means no client at all) apart from
        a full one that classified down to nothing ("export these, but none of
        them can be bridged today"). Those two produce the identical empty
        attach and need opposite handling — see ``bridge_client._replace_all``.
        """
        return len(self._store.all())

    def _spec_for(self, entry, failed_lookups: Optional[list] = None) -> Optional[EndpointSpec]:
        """One §4.1 ``EndpointSpec``, or ``None`` with a warning.

        ``failed_lookups``, when given, collects the id of a device Indigo could not be READ for
        (anything but "no such device"), so the caller can tell its list is incomplete.
        """
        device_id = entry.indigo_device_id
        dev = None
        for attempt in (1, 2):
            try:
                dev = self._device_lookup(device_id)
            except KeyError:
                dev = None                   # the one unambiguous "gone"
            except Exception as exc:  # pylint: disable=broad-except
                if attempt == 1:
                    continue                 # one re-read: a transient IPC hiccup usually clears
                # The lookup ITSELF failed twice: the device may well exist. Never queued for
                # permanent removal; left out of this build only, and said once per streak.
                if failed_lookups is not None:
                    failed_lookups.append(device_id)
                if device_id not in self._lookup_failed_said:
                    self._lookup_failed_said.add(device_id)
                    self._logger.warning(
                        "Matter bridge: could not read Indigo device %s (%s: %s) — it is left out of "
                        "this update. It is NOT deleted and its export is kept, but if this update is "
                        "a full re-sync its accessory is withdrawn from your ecosystems until the "
                        "next reconnect.", device_id, type(exc).__name__, exc)
                return None
            self._lookup_failed_said.discard(device_id)
            break
        if dev is None:
            # Issue #274: this is the ONE unambiguous case — the Indigo
            # device itself does not exist any more. Every OTHER reason this
            # method returns `None` below (excluded, re-typed, unknown role,
            # a states_for that raised) means the device still exists, so it
            # must NOT be destroyed — only "leave it out of this attach's
            # desired set", exactly as before this issue. Queued rather than
            # removed here: `endpoint_specs()` runs before `attach` completes
            # (often the very FIRST attach of a reconnect, before the client
            # is marked attached at all), and an explicit `remove_endpoint`
            # sent this early is refused with `not_attached` and silently
            # dropped (`_live_client`'s documented no-op) — the confirmed
            # fact would be lost. `_on_attached` drains this set once the
            # socket can actually carry the command.
            self._confirmed_deleted.add(device_id)
            return self._skip(device_id, "the Indigo device no longer exists")
        # The entry's OPTIONS are part of the question (ADR-0012): a custom
        # device is exportable BECAUSE the user declared which state is its
        # reading, so classifying without them would re-read every mapped
        # export as un-exportable and quietly drop it from the bridge.
        verdict = export_catalog.classify(dev, self._plugin_id, entry.options)
        # Positive test, not `not isinstance(..., Excluded)`. `classify` has
        # three outcomes now, and the third — a device that COULD be exported
        # once mapped — must fail this guard exactly like an exclusion does. A
        # negative test would let it through to the `eligible_roles` line and
        # raise there instead of skipping cleanly.
        if not isinstance(verdict, export_catalog.EligibleDevice):
            reason = getattr(verdict, "reason", "it is no longer exportable")
            return self._skip(device_id, f"it is no longer exportable: {reason}")
        if entry.role not in verdict.eligible_roles:
            return self._skip(device_id, f"it no longer offers the role {entry.role!r} "
                                         f"(now: {', '.join(verdict.eligible_roles)})")
        handler = export_handlers.handler_for(entry.role)
        if handler is None:
            return self._skip(device_id, f"the role {entry.role!r} is not one this plugin "
                                         "version can bridge")
        try:
            states = handler.published_states(dev, entry.options)
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.exception(exc)
            # The exception TEXT is deliberately not part of the dedupe key: a
            # message carrying a timestamp, an address or an attempt counter
            # differs on every attach and would defeat the latch entirely,
            # turning a permanently-broken device into a warning per reconnect.
            return self._skip(device_id, "its state could not be read", detail=str(exc))
        self._skipped.pop(device_id, None)
        # A spec IS a push: `attach` and `upsert_endpoint` both carry `states`
        # and the node applies them, so this is the snapshot every subsequent
        # diff is measured from (see :meth:`device_updated`). Seeding it here
        # rather than at the call site keeps the two paths that build a spec —
        # the attach provider and `upsert` — from having to remember.
        self._pushed[device_id] = dict(states)
        return EndpointSpec(
            indigo_device_id=device_id,
            role=entry.role,
            label=entry.label_for(str(getattr(dev, "name", "") or "")),
            reachable=reachable_of(dev),
            states=states,
            # Issue #293 — the wire never sees the plugin's own seed/learned
            # bookkeeping keys, only the EFFECTIVE colour-temperature pair,
            # and only when it differs from the generic 153/500 domain (see
            # `ct_bounds.wire_options` for why "differs" is the gate: an
            # ordinary export must stay byte-identical to before this
            # existed, which the exact wire-frame round-trip tests pin).
            options=ct_bounds.wire_options(entry.options),
            # Issue #240/#246 — whatever identity the entry has adopted
            # (a role change or a migrate), or today's default derivation
            # for an entry that has never moved off it.
            published_as=entry.published_as or published_id_for(device_id),
            # §4.1 issue #220 — evidence, not opinion. `is not None` (INCLUDING
            # a literal 0) is deliberately the opposite test to
            # `battery_percent`'s (which suppresses 0): the device factually
            # HAS a battery attribute the moment `batteryLevel` exists at all,
            # whatever its current value — a device/driver bug producing 0
            # does not make the battery stop existing — while the *reading* of
            # 0 is untrustworthy (issue #190) and must not be published as a
            # value. ADR-0003's evidence rule applied correctly to the same
            # attribute two different ways, on purpose — see `states` above
            # (built from `battery_percent`, which suppresses 0) for the other.
            battery=getattr(dev, "batteryLevel", None) is not None,
        )

    def _skip(self, device_id: int, why: str, detail: str = "") -> None:
        """Warn once per reason, then keep quiet — the provider runs per connect.

        ``why`` is the dedupe key and must be stable for a stable cause;
        ``detail`` is free-form context that goes in the line but never in the
        key (see the ``states_for`` call site for why that distinction exists).
        """
        # A device we are not sending is a device we are not pushing to, so its
        # snapshot is stale by definition; drop it and let the next successful
        # spec re-seed. This is also what bounds the dict for a device that has
        # been deleted from Indigo but not yet from the allow-list.
        self._pushed.pop(device_id, None)
        if self._skipped.get(device_id) != why:
            self._skipped[device_id] = why
            self._logger.warning(
                "Matter bridge: device %s is in the export list but will NOT be bridged — %s%s.",
                device_id, why, f" ({detail})" if detail else "")

    # ------------------------------------------------------------------
    # Indigo → node
    # ------------------------------------------------------------------
    def device_updated(self, orig_dev: Any, new_dev: Any) -> None:
        """Push what changed about an **already-known-exported** device.

        The caller has already established that this device is in the allow-list
        — that check is a set lookup on Indigo's thread and must stay there.

        **The diff is against the last state we PUSHED, not against
        ``orig_dev``** (E5). Every diff carries per-key tolerances
        (``export_handlers.ExportHandler.tolerances``), and a tolerance measured
        against the previous *Indigo reading* only ever bounds one step: a hue
        ramping 1° at a time past a ±1° tolerance reports "unchanged" on every
        single step, so the accessory sits at the colour it had when the ramp
        started while the lamp walks away from it — no error, no log line,
        unbounded drift. Measured against what the ecosystem was actually last
        told, the same tolerance bounds the *total* error at 1°, which is what
        a tolerance is supposed to mean. ``orig_dev`` is still needed, for the
        two things that are genuinely about the transition rather than about
        state: the rename and the reachability flip.
        """
        entry = self._store.get(new_dev.id)
        if entry is None:                      # removed between the check and here
            return
        handler = export_handlers.handler_for(entry.role)
        if handler is None:
            return                             # already warned by the provider
        client = self._live_client("the state update", new_dev.id)
        if client is None:
            return
        # Issue #379 — the node could not build this device's accessory and there is no endpoint
        # to push state INTO. A set_state would be refused (unknown device), so spend the change
        # on a rate-limited full upsert instead, which is what can actually fix it.
        if self._failed_without_endpoint(new_dev.id):
            self._retry_failed_export(client, new_dev.id)
            return
        # Issue #293 — every fresh CT reading feeds the learner BEFORE (and
        # independent of) the tolerance below: `CT_TOLERANCE_MIREDS` is
        # exactly the shortfall band the learner exists to see, so gating
        # this on `diff_from`'s own tolerance would hide the evidence from
        # the one place actually looking for it.
        self._feed_ct_learner(entry, new_dev, handler)
        # Issue #220 — a device that just STARTED reporting a battery has to be
        # RE-CREATED with PowerSource, not have `batteryLevel` folded into an
        # ordinary `set_state`: the live endpoint was built without it (§4.1's
        # `battery` flag was false at the time), and a `set_state` carrying
        # `batteryLevel` against it is refused by the node's own §4.1 guard —
        # a guard that exists BECAUSE of BRIDGE_PROTOCOL §4.1's measured trap
        # (a write into an undeclared attribute would otherwise succeed
        # silently into an attribute no controller could ever read), not
        # because the trap itself refuses anything. `upsert()` sends a full
        # spec, so the node recreates it — `registry.upsert`/`planReconcile`
        # both treat a battery GAIN as recreate-worthy, exactly like a role
        # change. A battery going away is deliberately NOT symmetric: nothing
        # here does anything for it, because the node's cluster set is
        # monotonic and `_report_stopped_keys` (below) already covers a
        # device that stops answering.
        had_battery = getattr(orig_dev, "batteryLevel", None) is not None
        has_battery = getattr(new_dev, "batteryLevel", None) is not None
        if has_battery and not had_battery:
            self._logger.warning(
                "Matter bridge: device %s (id %s) started reporting a battery — its accessory is "
                "being re-created so ecosystems can show it; its name/room in paired ecosystems "
                "may need re-assigning.", getattr(new_dev, "name", ""), new_dev.id)
            self.upsert(new_dev.id)
            return
        # Order matters only in that frames are applied in receipt order (§1):
        # identity first, then availability, then state.
        if entry.name_override is None and orig_dev.name != new_dev.name:
            self.upsert(new_dev.id)
        elif reachable_of(orig_dev) != reachable_of(new_dev):
            # An upsert already carries `reachable`, so only send the split
            # §3.5 command when we are not sending a whole spec anyway.
            self._fire(client.set_reachable(new_dev.id, reachable_of(new_dev)),
                       f"set_reachable dev {new_dev.id}")
        try:
            states, stopped = handler.diff_from(
                self._pushed.get(new_dev.id), new_dev, entry.options)
        except Exception as exc:  # pylint: disable=broad-except
            # Once per device per streak: this fires on every change of an
            # exported device, so a lamp on a dimmer ramp would otherwise write
            # one traceback per step — and a traceback with no device in it is
            # not a lead anyway.
            if new_dev.id not in self._update_failed:
                self._update_failed.add(new_dev.id)
                self._logger.error(
                    "Matter bridge: could not work out what changed about %s (id %s, exported "
                    "as %s) — %s. Its accessory will show stale state until this clears.",
                    getattr(new_dev, "name", ""), new_dev.id, entry.role, exc)
                self._logger.exception(exc)
            return
        self._update_failed.discard(new_dev.id)
        self._report_stopped_keys(new_dev, entry.role, stopped)
        if states:
            self._note_pushed(new_dev.id, states, handler)
            self._fire(client.set_state(new_dev.id, states), f"set_state dev {new_dev.id}")

    def _feed_ct_learner(self, entry, new_dev: Any, handler) -> None:
        """One fresh CT reading to the learner (#293), best-effort.

        A read failure here must not touch the ordinary push path at all —
        `device_updated`'s own try/except around `diff_from`, a few lines
        below, already owns reporting a broken device once per streak;
        duplicating that per-device dedupe for what is a two-line advisory
        read would be the Wrong Abstraction. `handler.published_states`
        rather than `states_for` so `entry.options` (needed to read the
        role's own colour channel correctly) is honoured identically to
        every other read of this device in this file.

        The read AND the ``observe`` call both live inside this one broad
        try: a read failure is re-reported by `diff_from`'s own guard a few
        lines below (same underlying handler, same device), so this method
        owes it no separate log — but a `_ct_learner.observe` failure has
        nowhere else to surface, and this call runs BEFORE the diff/push in
        `device_updated`, so letting it raise out of here would abort that
        device's real state push over what is only speculative bookkeeping.
        Degradation-path convention: the learner is best-effort and must
        never be able to take the reliable push down with it.
        """
        try:
            mireds = handler.published_states(new_dev, entry.options).get(
                export_handlers.STATE_COLOR_TEMP_MIREDS)
            if isinstance(mireds, int) and not isinstance(mireds, bool):
                self._ct_learner.observe(entry, mireds)
        except Exception:  # pylint: disable=broad-except
            return

    def _note_pushed(self, device_id: int, states: dict,
                      handler: Optional[export_handlers.ExportHandler] = None) -> None:
        """Fold a push into the device's snapshot.

        Merged rather than replaced because ``set_state`` args are partial by
        design (§3.4) and the node leaves keys it was not given untouched — so
        the snapshot has to mirror that or the next diff would re-send every
        key the last one happened not to include.

        Recorded when the push is *scheduled*, not when it is acknowledged.
        ``set_state`` is fire-and-forget and its failure mode is the socket
        being gone, which the next ``attach`` fully reconciles from
        ``states_for`` anyway — whereas waiting for an ack would mean holding
        Indigo's device thread on the node.

        ``handler`` closes issue #282 trap (b). A merge alone is wrong for
        :data:`export_handlers.ExportHandler.mode_alternating_keys`: push hue
        210, then the device flips to colour-temperature mode (a push carrying
        ``colorTempMireds``), then it returns to hue 210 — a plain merge still
        has ``hue: 210`` sitting in the snapshot from the first push, so
        ``_changed`` sees "unchanged" and the second hue push never goes out,
        leaving the node showing white for a colour the user just set again.
        Whenever this push carries any mode-alternating key, the *other*
        mode-alternating keys are evicted from the snapshot instead of merged
        over, so the next time the device returns to them they read as
        changed no matter what value they last held.
        """
        snapshot = self._pushed.setdefault(device_id, {})
        snapshot.update(states)
        if handler is not None and handler.mode_alternating_keys:
            published_now = frozenset(states) & handler.mode_alternating_keys
            if published_now:
                for key in handler.mode_alternating_keys - published_now:
                    snapshot.pop(key, None)

    def _report_stopped_keys(self, dev: Any, role: str, stopped: frozenset) -> None:
        """Say once when a device stops answering a key it used to publish.

        The protocol has no way to *push* an absence (see
        ``export_handlers.ExportHandler.diff_with_gaps`` for the full reasoning),
        so the ecosystem keeps the last value it was given — a sensor that has
        gone flat reads as its final temperature and a lock whose driver has
        lost the device reads "Locked" indefinitely. Keeping the last known good
        value is the least-bad answer; being quiet about it is not, because the
        symptom is a number that simply never changes again, which looks like
        nothing at all.

        Latched on the key SET, not merely on "there is a gap": a device that
        loses its temperature and then also loses its humidity has told us
        something new, and should say so.
        """
        if not stopped:
            self._stopped_keys.pop(dev.id, None)
            return
        if self._stopped_keys.get(dev.id) == stopped:
            return
        self._stopped_keys[dev.id] = stopped
        self._logger.warning(
            "Matter bridge: device %s (id %s, exported as %s) stopped reporting %s — paired "
            "ecosystems will keep showing the last known value for it until it reports again.",
            getattr(dev, "name", ""), dev.id, role, ", ".join(sorted(stopped)))

    def _live_client(self, what: str, device_id: int) -> Optional[BridgeClient]:
        """The client, but only while it can actually take an endpoint command.

        An incremental CRUD frame sent before ``attach`` completes is refused
        with ``not_attached`` (§1.1) — and would be pointless anyway, because
        the attach that is about to happen carries the full desired set and
        reconciles it (§3.1). So "not attached yet" is a no-op, not an error.

        Two of the three ways to be un-attached are NOT that, though, and both
        used to leave through this same silent ``return``:

        * **halted** — no reconnect is coming and no attach will reconcile
          anything, so the ecosystem shows stale state until a human acts;
        * **recovery** — the node is serving nothing at all until its
          endpoint-number map is rebuilt (§1.1).

        ``BridgeClient._log_dropped_state_push`` says exactly this, loudly, and
        is unreachable from here: the gate happens before ``set_state`` is ever
        called. So the message is replicated rather than routed through — the
        client's version cannot name the operation, and this one can.
        """
        client = self.client
        if client is None:
            self._logger.debug(
                "Matter bridge: no bridge client; dropping %s for device %s", what, device_id)
            return None
        if client.attached:
            return client
        if client.halted:
            self._logger.debug("Matter bridge: bridge client halted; dropping %s for device %s",
                               what, device_id)
            if not self._halted_reported:
                self._halted_reported = True
                self._logger.warning(
                    "Matter bridge: the bridge client is HALTED (%s) — device %s and everything "
                    "after it is NOT reaching any ecosystem, and nothing will retry on its own.",
                    client.halted_reason or "no reason recorded", device_id)
        elif client.recovery:
            self._logger.debug("Matter bridge: bridge in recovery; dropping %s for device %s",
                               what, device_id)
            if not self._recovery_reported:
                self._recovery_reported = True
                self._logger.warning(
                    "Matter bridge: the bridge node is awaiting an endpoint-map rebuild — "
                    "device %s and everything after it is NOT reaching any ecosystem.", device_id)
        else:
            self._logger.debug(
                "Matter bridge: bridge node not attached; dropping %s for device %s "
                "(the next attach reconciles it)", what, device_id)
        return None

    def upsert(self, device_id: int) -> None:
        """(Re)send one endpoint's full spec (§3.2). Fire-and-forget."""
        client = self._live_client("upsert_endpoint", device_id)
        if client is None:
            return
        entry = self._store.get(device_id)
        if entry is None:
            return
        spec = self._spec_for(entry)
        if spec is None:
            return
        async def _send() -> None:
            await client.upsert_endpoint(spec)
            self._note_upserted(device_id, spec)

        self._fire(_send(), f"upsert_endpoint dev {device_id}")

    def remove(self, device_id: int) -> None:
        """Drop one endpoint (§3.3). Fire-and-forget; idempotent on the node.

        Every caller of THIS method (``deviceDeleted``, the export dialog's
        "Remove", and the confirmed-deleted sweep in :meth:`_on_attached`)
        knows unambiguously that the device is not coming back, so the node
        destroys the endpoint-map record along with the live endpoint
        (issue #274) — see ``bridge_client.BridgeClient.remove_endpoint`` and
        ``bridge_protocol.BridgeProtocol.build_remove_endpoint``. `replace()`'s
        two-command role-change sequence does NOT go through this method — it
        calls ``client.remove_endpoint`` directly, because its removal is
        deliberately followed by an ``upsert_endpoint`` for a related identity.
        """
        self._skipped.pop(device_id, None)
        self._update_failed.discard(device_id)
        self._stopped_keys.pop(device_id, None)
        self._no_op_reported.pop(device_id, None)
        # The snapshot dies with the export — that is what bounds it (E5).
        self._pushed.pop(device_id, None)
        # #293 — the learner's own in-progress state (a commanded reference,
        # a shortfall streak) is per-device too and must not outlive the
        # export, or a device_id later reused by a deleted-and-recreated
        # Indigo device would inherit evidence about different hardware.
        self._ct_learner.forget(device_id)
        client = self._live_client("remove_endpoint", device_id)
        if client is None:
            return
        async def _send() -> None:
            await client.remove_endpoint(device_id)
            self._note_removed(device_id)

        self._fire(_send(), f"remove_endpoint dev {device_id}")

    def replace(self, device_id: int) -> None:
        """Remove one endpoint and add it back, because its **published
        identity** changed.

        A **role change** is the reason: §4.1 rejects a role change on an
        existing endpoint (``role_change``) — ecosystems cache the Matter
        device type per endpoint — so the only way through is remove-then-add,
        and the accessory is genuinely new to every paired ecosystem
        afterwards: it loses its name and room assignment there, which is why
        the dialog says so out loud rather than letting the user discover it
        in the Home app.

        The remove lands FIRST and unconditionally: if the add half cannot be
        built the accessory is already gone from every ecosystem, so both
        bail-outs below say so rather than returning in silence.

        **A node-side failure of either half still arrives as an exception** (#379):
        ``remove_endpoint`` and ``upsert_endpoint`` are unchanged on the wire and answer
        ``internal`` when they fail, even from bridge-node 0.19.0, so this is not one of the
        calls that can "succeed with failures". What 0.19.0 adds is a record of the failed
        identity in ``failedEndpoints``, which the next status poll (<= ~15s) also logs and shows on
        the health device and in the export dialog. A failure here is therefore reported both ways.
        """
        client = self._live_client("the identity change", device_id)
        if client is None:
            return

        async def _recreate() -> None:
            await client.remove_endpoint(device_id)
            self._note_removed(device_id)
            entry = self._store.get(device_id)
            if entry is None:
                self._logger.warning(
                    "Matter bridge: device %s's OLD accessory has been removed from every paired "
                    "ecosystem, but it is no longer in the export list, so no replacement was "
                    "added. If that un-export was deliberate, nothing more is needed; otherwise "
                    "re-export the device and the accessory comes back at the next "
                    "reconnect/attach.", device_id)
                return
            spec = self._spec_for(entry)
            if spec is None:
                self._logger.warning(
                    "Matter bridge: device %s's OLD accessory has been removed from every paired "
                    "ecosystem, but the replacement could NOT be built (the reason is logged "
                    "above). The accessory returns at the next reconnect/attach once the device "
                    "is exportable again.", device_id)
                return
            await client.upsert_endpoint(spec)
            self._note_upserted(device_id, spec)

        self._fire(_recreate(), f"identity change for dev {device_id}",
                   lost=f"device {device_id}'s accessory has been removed and NOT re-added; it "
                        "returns at the next reconnect/attach")

    # ------------------------------------------------------------------
    # Node → Indigo (§5 command events; runs on the loop thread)
    # ------------------------------------------------------------------
    def on_command(self, command: bridge_protocol.BridgeCommand) -> None:
        """Apply one ecosystem-originated action to its Indigo device.

        Called from the client's frame loop, i.e. on the asyncio thread — and
        since E5 it does no Indigo IPC there. Everything from
        ``indigo.devices[id]`` onwards runs in
        :meth:`_command_worker`'s executor, because both halves of the tail are
        blocking calls into IndigoServer and this loop is **shared with the
        inbound matter-server client**: a slow Indigo server would otherwise
        stall live Matter device updates behind somebody pressing a button in
        the Home app. (That `indigo.*` device commands are safe from a
        non-Indigo thread at all remains unverified from the docs — the
        precedent, ``device_sync.apply_states``, covers state *writes* on our
        own devices. Moving them onto a worker thread does not change that
        claim; it only stops them blocking the loop.)

        The store lookup and the role lookup stay on the loop deliberately: both
        are in-process dictionary reads, and doing them here means a command for
        a device nobody exports costs no thread hop at all.
        """
        device_id = command.indigo_device_id
        # The client the command arrived through, captured now: it is the one whose connection
        # the command is stamped with, and the only one a permission question may go to.
        client = self.client
        entry = self._store.get(device_id)
        if entry is None:
            # PRD §7 race row: the endpoint outlived the allow-list entry.
            self._logger.warning(
                "Matter bridge: the bridge node sent %r for Indigo device %s, which is not "
                "exported — ignoring. The accessory should disappear at the next reconnect.",
                command.command, device_id)
            self._answer_command(client, command, False, REASON_NOT_EXPORTED)
            return
        handler = export_handlers.handler_for(entry.role)
        if handler is None:
            self._logger.warning(
                "Matter bridge: %r arrived for device %s exported as %s, a role this version "
                "cannot bridge — ignoring.", command.command, device_id, entry.role)
            self._answer_command(client, command, False, REASON_ROLE_NOT_BRIDGED)
            return
        self._fire(self._dispatch_off_loop(command, entry, handler, client),
                   f"{command.command} for dev {device_id}")

    def _answer_command(self, client, command, ok: bool, reason: Optional[str] = None) -> None:
        """Send the ``command_result`` for a command that carried a ``commandId`` (ADR-0023).

        Best effort and never raises: a ``command`` without an id is not answered at all, a
        missing or closed client cannot be answered through (the node's own wait ends that
        command). A send failure, or a result the node did not want, is logged at debug by
        :meth:`BridgeClient.command_result` and left at that for ``ok: false``. For ``ok: true``
        it is a WARNING (see :meth:`_report_result`): the lock was moved and the controller may
        have been told it failed.
        """
        if not command.command_id:
            return
        if client is None:
            self._logger.debug(
                "Matter bridge: no bridge client to report %r for device %s on (command %s)",
                command.command, command.indigo_device_id, command.command_id)
            return
        try:
            result = client.command_result(command.command_id, ok, reason)
        except Exception:  # pylint: disable=broad-except
            # Only a bug can land here (building the coroutine does no I/O).
            self._logger.warning("Matter bridge: could not build the result for command %s",
                                 command.command_id, exc_info=True)
            return
        scheduled = self._fire(self._report_result(result, command, ok),
                               f"command_result for dev {command.indigo_device_id}")
        if not scheduled:
            # The wrapper never ran, so the coroutine it would have awaited never started either.
            close = getattr(result, "close", None)
            if close is not None:
                close()
            if ok:
                self._warn_unreported(command)

    async def _report_result(self, result, command, ok: bool) -> None:
        """Await ``client.command_result`` and warn when an ``ok: true`` did not land."""
        try:
            accepted = await result
        except Exception:  # pylint: disable=broad-except
            self._logger.debug("Matter bridge: reporting command %s failed", command.command_id,
                               exc_info=True)
            accepted = False
        if ok and accepted is not True:
            self._warn_unreported(command)

    def _warn_unreported(self, command) -> None:
        """The lock command was carried out in Indigo but the node was not (or may not have been) told."""
        label = self._command_labels.get(command.indigo_device_id) or \
            f"Indigo device {command.indigo_device_id}"
        self._logger.warning(
            'Matter bridge: the %s command for "%s" WAS carried out in Indigo, but the bridge '
            "node did not accept the report of it (it had already told the controller the "
            "command failed, or the report could not be sent). The controller (e.g. Apple Home) "
            "was or may have been told it failed; its tile corrects at the next state update. "
            "Check the lock's actual state.", command.command, label)

    def _answer_when_done(self, future, command, client) -> None:
        """Answer an id-bearing command from the completion of its worker future (ADR-0023).

        Runs when the work FINISHES, not when :data:`COMMAND_TIMEOUT` stops waiting for it, so
        a call that returns late is still answered. Runs on the loop thread (an asyncio future
        callback), and never raises.
        """
        if not command.command_id:
            return
        try:
            if future.cancelled():
                # `stop()` shut the executor down before this one started.
                ok, reason = False, REASON_BRIDGE_STOPPING
            elif future.exception() is not None:
                # Raised before `handler.dispatch` returned (see `_apply_command`).
                ok, reason = False, REASON_COMMAND_FAILED
            else:
                outcome = future.result()
                ok, reason = outcome if isinstance(outcome, tuple) else (False, REASON_COMMAND_FAILED)
            self._answer_command(client, command, ok, reason)
        except Exception:  # pylint: disable=broad-except
            # Only a bug can land here.
            self._logger.warning("Matter bridge: could not answer command %s",
                                 command.command_id, exc_info=True)

    async def _dispatch_off_loop(self, command, entry, handler, client=None) -> None:
        """Run :meth:`_apply_command` on the command worker, under a deadline.

        **The deadline is the whole point.** One worker gives per-device FIFO
        (see :meth:`_command_worker`), and the price of that is that one wedged
        ``indigo.*`` call — a Z-Wave device that has stopped answering, a driver
        holding a lock — blocks every subsequent command for every exported
        device. Unbounded and unwatched, that is an outage with **no log output
        at all**: the frames keep arriving, the queue keeps growing, and from
        Indigo's side nothing happened.

        A timeout does not un-wedge the worker — the thread is still stuck in
        the call, and there is no way to interrupt it — so this is not a
        recovery. It is the thing that makes the failure *nameable*: which
        command, on which device, is the one that stopped.

        **And it deliberately does not correct the ecosystem.** :meth:`_correct`
        is the answer to a dispatch that *returned* a failure; there is no
        version of it that helps here. Reading the device back is itself Indigo
        IPC, so it would either queue behind the very call that is wedged (the
        worker is single-threaded, which is the whole point) or run on the loop
        — the one thing E5 moved off it — and the device it would be reading is
        the one that has stopped answering. So the ecosystem goes on showing the
        command it optimistically applied, and the log says so out loud rather
        than leaving the user to infer it.
        """
        worker = self._command_worker()
        if worker is None:
            self._answer_command(client, command, False, REASON_BRIDGE_STOPPING)
            return
        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(
                worker, self._apply_command, command, entry, handler, client)
        except RuntimeError:
            # The executor was shut down between `_command_worker` and here.
            self._answer_command(client, command, False, REASON_BRIDGE_STOPPING)
            raise
        # Only once it is really submitted, or a failed submit would read as outstanding forever.
        self._submitted += 1
        # Counted where it actually finishes, not where we stop waiting: a
        # `run_in_executor` future cannot be cancelled once the thread has
        # picked it up, so a timed-out command is still running and must still
        # read as outstanding. `shield` is what keeps `wait_for` from pretending
        # otherwise. The callback also retrieves the result, so a late failure
        # is not an un-retrieved exception.
        future.add_done_callback(self._note_command_done)
        # ADR-0023: a command with an id is answered when its future completes, however late.
        future.add_done_callback(lambda fut: self._answer_when_done(fut, command, client))
        try:
            await asyncio.wait_for(asyncio.shield(future), timeout=COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            if command.command_id:
                self._logger.error(
                    "Matter bridge: %r for device %s (%s) has not returned after %.0fs. The "
                    "command worker is single-threaded, so every §5 command after it is queued "
                    "behind this one, so check what the worker is stuck on (it may be a different "
                    "device). The bridge node has already told the controller this command "
                    "failed (it gives up after 8 seconds). If the command has not started yet "
                    "it will not be run; if it is already in progress in Indigo it may still "
                    "complete late, so check the lock's actual state. Any late result is still "
                    "reported to the node.",
                    command.command, command.indigo_device_id, entry.role, COMMAND_TIMEOUT)
                return
            self._logger.error(
                "Matter bridge: %r for device %s (%s) has not returned after %.0fs. The command "
                "worker is single-threaded, so every §5 command after it is queued behind this "
                "one — check whether that Indigo device or its plugin is responding. The "
                "ecosystem that sent it already shows it as done and NOTHING will correct that "
                "until the device next reports or the bridge re-attaches.",
                command.command, command.indigo_device_id, entry.role, COMMAND_TIMEOUT)

    def _note_command_done(self, future) -> None:
        """One dispatch finished, whenever that turned out to be."""
        self._completed += 1
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            self._logger.warning("Matter bridge: a §5 command dispatch failed — %s", exc)

    def _command_worker(self):
        """The single thread §5 commands are applied on. Built on first use.

        **One worker, and that is a correctness choice, not a resource one.**
        §4.2 commands are state changes on a specific accessory, and a pool
        would let two for the same device run concurrently — a `setLevel 20`
        overtaking a `setLevel 80` leaves the lamp at the wrong brightness with
        nothing to correct it, because both "succeeded". A single worker makes
        the executor FIFO, which contains per-device FIFO, and matches the
        receipt order §1 already promises for the frames themselves. The cost is
        nil: these are human-paced button presses.
        """
        if self._stopped:
            # A coroutine that was already queued on the loop when `stop()` ran
            # would otherwise build a brand-new worker thread underneath a
            # bridge that has shut down, and nothing would ever join it.
            self._logger.debug("Matter bridge: command worker requested after stop; ignoring")
            return None
        if self._executor is None:
            self._executor = self._executor_factory()
        return self._executor

    # One return per exit path IS the design: ADR-0023 requires each to carry its own reason.
    # pylint: disable-next=too-many-return-statements
    def _apply_command(self, command: bridge_protocol.BridgeCommand, entry, handler,
                       client=None) -> tuple:
        """The blocking half of :meth:`on_command`. Runs on the command worker.

        Returns ``(ok, reason)``, which only matters for a command that carries a
        ``commandId`` (ADR-0023): ``ok`` is ``True`` only when ``handler.dispatch`` returned
        normally and reported neither "role does not define this" nor a no-op. Anything that
        goes wrong BEFORE dispatch returns is ``ok: False``; anything after it (the
        corrective or commanded-state push) cannot change an ``ok: True``, because the Indigo
        call has already happened.
        """
        device_id = command.indigo_device_id
        try:
            dev = self._device_lookup(device_id)
        except KeyError:
            dev = None
        except Exception as exc:  # pylint: disable=broad-except
            # Anything but KeyError means the lookup ITSELF failed: the device may well exist.
            cause = exc.__cause__ or exc          # DeviceLookupFailed wraps the real error
            self._logger.warning(
                "Matter bridge: could not read Indigo device %s to apply %r (%s: %s). That is "
                "NOT the device having been deleted — Indigo failed to answer — so the command "
                "was not run.", device_id, command.command, type(cause).__name__, cause)
            return False, REASON_LOOKUP_FAILED
        if dev is None:
            self._logger.warning(
                "Matter bridge: %r arrived for device %s, which no longer exists in Indigo — "
                "ignoring.", command.command, device_id)
            return False, REASON_DEVICE_GONE
        self._command_labels[device_id] = str(getattr(dev, "name", device_id))
        if command.command_id:
            refusal = self._ask_permission(command, client)
            if refusal is not None:
                self._logger.warning(
                    'Matter bridge: the %s command for "%s" was NOT run — %s. Nothing was sent '
                    "to the device.", command.command, getattr(dev, "name", device_id),
                    _PERMISSION_REFUSAL_TEXT.get(refusal, _PERMISSION_REFUSAL_FALLBACK))
                # The node is told a wire reason; the log said what really happened.
                return False, (REASON_NO_PERMISSION_ANSWER if refusal == _REFUSAL_COULD_NOT_ASK
                               else refusal)
        if (command.command == export_handlers.COMMAND_ON_OFF
                and command.args.get(bridge_protocol.KEY_REASON) == bridge_protocol.COUNTDOWN_LOST_REASON):
            # #203: the node raised this off itself, not an ecosystem — say so in the
            # Indigo log, or nobody can tell why the light went off.
            self._logger.info(
                'Matter export: turning "%s" off — its timed-on countdown was lost when the '
                'bridge node restarted', getattr(dev, "name", device_id))
        try:
            outcome = handler.dispatch(command.command, command.args, dev, entry.options)
        except Exception as exc:  # pylint: disable=broad-except
            # With a commandId the controller is answered "failed" (the result below), so it does
            # not still show the state it asked for; without one it was told "done" already.
            aftermath = ("The controller (for example Apple Home) is told the command failed, and "
                         "Indigo tries to push the real state back as well." if command.command_id else
                         "The ecosystem still shows the state it asked for; pushing the real one back.")
            self._logger.error(
                "Matter bridge: %r failed for device %s (%s) with args %r — %s. %s",
                command.command, device_id, entry.role, command.args, exc, aftermath)
            self._logger.exception(exc)
            self._correct(handler, dev, device_id, entry.options)
            return False, REASON_DISPATCH_FAILED
        # `dispatch` returned normally: the answer is now settled, whatever happens below.
        if outcome is False:
            self._logger.warning(
                "Matter bridge: the bridge node sent %r for device %s (%s), which that role "
                "does not define — ignoring.", command.command, device_id, entry.role)
            return False, REASON_NOT_DEFINED
        if isinstance(outcome, str):
            self._report_no_op(command.command, device_id, entry.role, outcome)
            return False, REASON_NO_CHANGE
        self._no_op_reported.pop(device_id, None)
        # Issue #281 — a successful dispatch used to log nothing at all,
        # which cost an hour of misattribution (a command was reaching
        # Indigo fine; the symptom was somewhere else entirely, but there
        # was no line here to rule this step out quickly). One DEBUG line
        # per dispatched command is enough to confirm "it got this far".
        self._logger.debug(
            "Matter bridge: %r dispatched to device %s (%s, id %s) with args %r",
            command.command, getattr(dev, "name", ""), entry.role, device_id, command.args)
        try:
            commanded = handler.commanded_states(command.command, command.args)
            if commanded:
                self._push_commanded(command, entry, handler, commanded)
        except Exception as exc:  # pylint: disable=broad-except
            if not command.command_id:
                raise
            # Unchanged for a command without an id (it propagates to `_note_command_done`).
            # With one, the Indigo call has happened, so the result stays ok: true.
            self._logger.warning(
                "Matter bridge: the %r command reached Indigo device %s, but updating the "
                "accessory's state afterwards failed (%s: %s).",
                command.command, device_id, type(exc).__name__, exc)
        return True, None

    # One return per outcome IS the design: each refusal carries its own reason (ADR-0023).
    # pylint: disable-next=too-many-return-statements
    def _ask_permission(self, command, client) -> Optional[str]:
        """Ask the node whether this lock command may still run; ``None`` means yes (ADR-0023).

        Runs on the command worker, immediately before ``handler.dispatch`` and after the
        device lookup. **It blocks the worker on the event loop** (``submit(...).result``), which
        is safe only because nothing on the loop ever waits for the worker: the loop dispatches
        with ``run_in_executor`` and awaits the future, it does not block on it, and
        ``on_command`` returns without waiting. The begin therefore always gets a free loop.

        Only an answer of exactly ``accepted: true`` permits. Every other outcome is a refusal,
        and a late ``accepted: true`` (after the wait ended) changes nothing: this has returned,
        so nothing is dispatched, and the ``ok: false`` that follows reaches the node after the
        begin and fails the invoke at once.
        """
        if client is None:
            return REASON_BRIDGE_STOPPING
        coro = client.command_begin(command.command_id, command.connection_id, COMMAND_BEGIN_WAIT)
        try:
            future = self._runtime.submit(coro)
        except Exception as exc:  # pylint: disable=broad-except
            # The loop is stopped or closed (the bridge is going down), or the coroutine could
            # not be scheduled: nothing was asked, so nothing is permitted. The coroutine never
            # started, so close it rather than leave a "never awaited" warning behind.
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            self._logger.debug("Matter bridge: could not ask permission for command %s (%s)",
                               command.command_id, exc)
            return _REFUSAL_COULD_NOT_ASK
        try:
            accepted = future.result(timeout=COMMAND_BEGIN_WAIT)
        except StaleConnection:
            return REASON_CONNECTION_CHANGED
        except bridge_protocol.BridgeProtocolError as exc:
            # An error response (e.g. not_attached from a socket that was superseded).
            self._logger.debug("Matter bridge: node refused command_begin for %s (%s)",
                               command.command_id, exc)
            return REASON_REFUSED
        except (TimeoutError, concurrent.futures.TimeoutError, concurrent.futures.CancelledError,
                ConnectionError, *WS_ERRORS) as exc:
            # No answer in time, the loop was stopped under the request, or it could not be sent.
            future.cancel()
            self._logger.debug("Matter bridge: no answer to command_begin for %s (%s)",
                               command.command_id, type(exc).__name__)
            return REASON_NO_PERMISSION_ANSWER
        except Exception:  # pylint: disable=broad-except
            # Anything else is a programming error, not an outage: say so, but still refuse.
            future.cancel()
            self._logger.warning(
                "Matter bridge: asking permission for command %s failed unexpectedly; the "
                "command was refused.", command.command_id, exc_info=True)
            return REASON_NO_PERMISSION_ANSWER
        return None if accepted is True else REASON_REFUSED

    def _report_no_op(self, command: str, device_id: int, role: str, reason: str) -> None:
        """Say once when a command was accepted and lawfully changed nothing.

        The third dispatch outcome (``export_handlers.ExportHandler.dispatch``).
        It is neither an error — the role declares the command and §4.2 says it
        must — nor a success worth being silent about: the user pressed
        something in an ecosystem and the house did not move, and until now the
        only trace was a debug line from a stateless handler that could not name
        the device.

        Latched on the *reason* rather than the command name so the message a
        user can act on is said once per streak, however many times the
        ecosystem repeats the request.
        """
        if self._no_op_reported.get(device_id) == reason:
            return
        self._no_op_reported[device_id] = reason
        self._logger.warning(
            "Matter bridge: %r reached device %s (exported as %s) but changed nothing — %s.",
            command, device_id, role, reason)

    def _correct(self, handler, dev: Any, device_id: int,
                 options: Optional[dict] = None) -> None:
        """Push the device's real state after a command we could not apply (F5).

        An ecosystem applies a command optimistically the moment it sends it —
        the Home tile flips before anything reaches Indigo. If the dispatch then
        fails, logging and returning leaves Home showing "on" and the lamp off,
        permanently, until something else happens to that device. Re-reading and
        pushing the truth is the only thing that closes that gap, and it is safe
        to do unconditionally: ``set_state`` is fire-and-forget and the node
        echo-guards its own writes (§6.4).

        **``options`` is not optional in practice, whatever the signature says.**
        The export's §4.1 options are what a role's snapshot *means*: read an
        inverted covering without them and ``states_for`` returns ``100 -
        actual``, so a failed ``goToPosition`` on a blind wired backwards
        "corrected" the ecosystem to the mirror image of where the blind really
        is — a wrong answer pushed with the full authority of the truth, and
        stickier than the stale value it replaced because it looks like a fresh
        report. Every caller threads the entry's options through.
        """
        client = self._live_client("the corrective state push", device_id)
        if client is None:
            return
        try:
            states = handler.states_for(dev, options)
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.warning(
                "Matter bridge: could not read device %s back to correct the ecosystem (%s) — "
                "it will show the failed command's state until the next attach.", device_id, exc)
            return
        if not states:
            # The promise was made one line up ("pushing the real one back"), so
            # the case where there is no real one to push cannot be a silent
            # return. It is the same absence `diff_with_gaps` reports: a lock
            # whose `onState` is None has no truth to tell.
            self._logger.warning(
                "Matter bridge: cannot push truth for device %s — it reports no readable state "
                "at all, so the ecosystem keeps showing the command that failed.", device_id)
            return
        self._note_pushed(device_id, states, handler)
        self._fire(client.set_state(device_id, states),
                   f"corrective set_state dev {device_id}")

    def _push_commanded(self, command, _entry, handler, commanded: dict) -> None:
        """Push a SUCCESSFUL command's own values as the device's new state
        (ADR-0013).

        Runs on the command worker, exactly like :meth:`_correct` — both are
        called from :meth:`_apply_command`, after the blocking Indigo call has
        already returned.

        This is the deliberate, scoped exception to "the node reports only
        Indigo-confirmed truth" (#143/#201): a device that permanently clamps
        a commanded colour temperature echoes a value the ecosystem never
        wrote, and the pair loops forever — issue #281, Apple adaptive
        lighting re-asserting on a ~3s cadence across seven lights in one
        evening. Pushing the commanded, plugin-clamped value converges the
        fabric attribute to what was actually asked for; the handler's own
        tolerance (:data:`export_handlers.CT_TOLERANCE_MIREDS`) is what stops
        the device's next, contradicting echo from reopening the gap.

        If the client is not live, nothing is noted either — same as every
        other push in this file. The next ``attach`` reseeds the snapshot from
        device truth, and the next real ecosystem write reconverges on its
        own; nothing here needs to retry (self-healing, per ADR-0013).

        Passing ``handler`` through to :meth:`_note_pushed` is load-bearing,
        not incidental: it is what evicts a mode-alternating sibling
        (:data:`export_handlers.ExportHandler.mode_alternating_keys`) rather
        than leaving it stale in the snapshot — the #282 trap (b) this file
        already guards against on every other push.

        ``_entry`` is accepted but deliberately unused: ``commanded_states``
        sees no export options today because no option can invert or rescale
        mireds. A future role adopting this hook for an option-bearing key
        (``windowCovering``'s ``invert`` is the canonical trap — see
        :meth:`_correct`'s warning) must thread ``_entry.options`` through
        first.

        Issue #293 — the ``setColorTemp`` commanded reference is recorded for
        the learner FIRST, before the live-client gate below: a stale prefs
        write during a bridge outage is still Indigo-confirmed truth about
        what was asked, and the freshness window (not the bridge's
        connectivity) is what should decide whether a later echo still
        answers it.
        """
        device_id = command.indigo_device_id
        if command.command == export_handlers.COMMAND_SET_COLOR_TEMP:
            ct_mireds = commanded.get(export_handlers.STATE_COLOR_TEMP_MIREDS)
            if isinstance(ct_mireds, int) and not isinstance(ct_mireds, bool):
                self._ct_learner.record_commanded(device_id, ct_mireds)
        client = self._live_client("the commanded-state push", device_id)
        if client is None:
            return
        self._logger.debug(
            "Matter bridge: pushing commanded state %r for device %s (ADR-0013)",
            commanded, device_id)
        self._note_pushed(device_id, commanded, handler)
        self._fire(client.set_state(device_id, commanded),
                   f"commanded set_state dev {device_id}")

    def _purge_confirmed_deleted(self) -> None:
        """Close the #274 gap: a device deleted while the plugin was DOWN.

        `deviceDeleted` already handles a live deletion — it removes the
        allow-list entry and calls :meth:`remove` the moment Indigo reports
        the deletion. The gap is a deletion Indigo
        reported to nobody, because the plugin was not running to hear it:
        the entry sits in the allow-list until the next attach's
        `endpoint_specs()` re-classifies it and `_spec_for` finds no device
        behind it. This is that discovery's other half — called from
        :meth:`_on_attached`, the first moment after that attach the wire can
        actually carry a `remove_endpoint` (see `_spec_for`'s comment for why
        it cannot be sent any earlier).

        Mirrors `deviceDeleted` exactly: drop the allow-list entry, THEN tell
        the bridge node to destroy the accessory. A store write failing here
        costs a retry at the NEXT attach (the entry simply gets re-classified
        and re-queued) rather than a silently lost removal.
        """
        if not self._confirmed_deleted:
            return
        device_ids, self._confirmed_deleted = self._confirmed_deleted, set()
        for device_id in sorted(device_ids):
            try:
                self._store.remove(device_id)
            except Exception as exc:  # pylint: disable=broad-except
                self._logger.error(
                    "Matter bridge: removing device %s (deleted while the plugin was not running) "
                    "from the export list FAILED — %s", device_id, exc)
                self._logger.exception(exc)
            self._logger.info(
                "Matter bridge: device %s no longer exists in Indigo — removing its Matter "
                "accessory permanently (it was deleted while the plugin was not running)",
                device_id)
            self.remove(device_id)

    # ------------------------------------------------------------------
    # Client callbacks
    # ------------------------------------------------------------------
    def _on_attached(self, status, carried_replace_all: bool = False) -> None:
        """A successful attach ends every outage, so it clears every latch.

        **One exception, chosen on purpose: the export-failure latch** (#379,
        :attr:`_failure_said`) survives an attach. A reconnect that re-reports the same
        standing failure is noise, not news, and the socket bouncing is exactly when it would
        otherwise repeat; the diff against the node's CURRENT list inside
        :meth:`_apply_export_failures` is what says a failure is new, changed or gone. A new
        plugin run starts with an empty latch (it is memory only), so it says each standing
        failure once.

        ``carried_replace_all`` is what the completed attach actually SENT, and
        it is the only safe thing to discharge the debt on. Reading live state
        here instead — "is a debt recorded now?" — discharged a debt that was
        written *while this attach was in flight*: the user empties the
        allow-list at the moment a reconnect lands, the reconnect's attach never
        carried the intent, and one step later the flag is cleared with a log
        line asserting an un-export that never happened. The accessories stay in
        every ecosystem, and nothing is left that knows they should not.
        """
        self._purge_confirmed_deleted()
        self._disconnect_ticks = 0
        self._poll_fail_ticks = 0
        self._unreachable_reported = False
        # The restart we were waiting out has landed, so close its window early
        # (#340). Left to expire on its own, a node that came back and then died
        # for real inside the remaining seconds would be reported as "still
        # restarting" — the window must mean "we are waiting for THIS bounce",
        # not "the last 30 seconds were forgiven". Through the named closer, so
        # there is exactly one body that knows what closing involves.
        self._clear_stopped_by_user()      # the node is back: nothing is stopped (#342)
        self.cancel_expected_restart()
        self._halted_reported = False
        self._recovery_reported = False
        self._refusal_reported = None
        # The attach's own §4.3 report is the fabric set's only source on a fresh
        # connection: `fabrics_changed` fires on CHANGES, so a bridge that has
        # been paired for months emits nothing at all and the §5.5 readout would
        # sit on "not known yet" forever.
        self.fabrics = list(getattr(status, "fabrics", ()) or [])
        # ⊗ The §5.5 window readout's other half. `window_expires_at` is written
        # by the pairing menu and cleared only by the §5 `window_closed` event,
        # which the node does NOT send on shutdown — so a plugin reload during a
        # real window left it None and the readout HID an open window, while a
        # node restart after one left it set forever. An attach is the one moment
        # both sides are present and the node can simply be asked. Fire-and-
        # forget: a readout is not worth blocking a handshake for.
        self._fire(self._refresh_pairing_window(), "reading the bridge node's pairing window")
        self._logger.info("Matter bridge: bridge node attached — %d endpoint(s) live, %s",
                          status.endpoint_count,
                          "commissioned" if status.commissioned else "not yet paired")
        # The failure report is handled BEFORE the node's prefixed warnings are filtered: they are
        # hidden only when this fully handled the list (see `_report_node_warnings`).
        self._apply_export_failures(status)
        self._report_node_warnings(status)
        self._check_bridge_version()
        self._health._apply_subscription_churn(  # pylint: disable=protected-access
            getattr(status, "subscription_churn", None), getattr(status, "fabrics", None))
        self._health._apply_session_hygiene(  # pylint: disable=protected-access
            getattr(status, "session_hygiene", None))
        if carried_replace_all and self._pending_replace_all():
            self._settle_un_export(status)

    def _settle_un_export(self, status) -> None:
        """The ONE place the un-export debt rule lives (#379): an attach that CARRIED
        ``replace_all`` was answered with ``status``; pay the debt or keep it.

        Used by :meth:`_on_attached` (a handshake or a mid-session attach) and by
        :meth:`_retry_stuck_un_export` (a periodic re-send, which is NOT a reconnect and so must
        not run :meth:`_on_attached`'s latch resets). Callers have already run
        :meth:`_apply_export_failures` and :meth:`_report_node_warnings` on ``status``.

        A ``remove`` entry, or anything the plugin cannot confirm (unreadable entries, a list that
        is not a list, an unknown stage), keeps the debt: the client and agent stay up, and the
        warning is latched on ``(stuck, unconfirmable)`` so a standing fault is said when it
        starts or changes, not at every retry. Discharging says so once and re-arms the latch.
        """
        owed = self._pending_replace_all()
        stuck, unconfirmable = self._removal_verdict(status)
        if stuck or unconfirmable:
            self._debt_stuck = True
            if self._debt_stuck_said != (stuck, unconfirmable, self._un_export_mode()):
                self._say_un_export_stuck(stuck, unconfirmable)
            return
        self._debt_stuck = False
        self._debt_stuck_said = None
        self._clear_pending_replace_all()
        self._logger.info(
            "Matter bridge: the outstanding un-export completed — %d accessory record(s) "
            "removed from the bridge node; paired ecosystems will drop them.", owed)
        if len(self._store) == 0:
            # XG5 again: nothing is exported, so nothing needs a socket —
            # and, since E7, nothing needs an agent either. Only when the
            # list is still empty: a debt discharged by an attach that also
            # carried real endpoints is an export we must keep serving, not
            # one to hang up on.
            #
            # Known, pre-existing window (as on main): an export landing between the
            # empty-store check above and this drop finds a live client in `start()` and
            # returns, so it can be left with no client until the next export change or a
            # restart. Not closed here: `start()` is unlocked and runs launchctl, so calling
            # it from the loop would race an Indigo-thread `start()`.
            self._stop_soon("closing the bridge client after the outstanding un-export")
            self._fire(self._stop_agent_off_loop(),
                       "stopping the bridge agent after the outstanding un-export")

    def _un_export_mode(self) -> str:
        """``"retry"`` while the poll retries a stuck un-export (nothing exported), else
        ``"reconnect"`` (devices are exported: it waits for the next reconnect or plugin start)."""
        return "retry" if len(self._store) == 0 else "reconnect"

    def _say_un_export_stuck(self, stuck: int, unconfirmable: bool) -> None:
        """The "NOT finished" warning, latched on ``(stuck, unconfirmable, mode)`` so the last
        thing said about WHEN it is retried stays true."""
        self._debt_stuck_said = (stuck, unconfirmable, self._un_export_mode())
        self._logger.warning(
            "Matter bridge: the un-export is NOT finished — %s. It is recorded; %s",
            self._un_export_stuck_text(stuck, unconfirmable), self._un_export_retry_text())

    def _un_export_retry_text(self) -> str:
        """What will really happen to a stuck un-export (it depends on whether anything is exported)."""
        if len(self._store) == 0:
            return ("the plugin tries again about every %d minutes while the bridge node stays "
                    "connected, and at every reconnect." % int(UN_EXPORT_RETRY_INTERVAL // 60))
        return ("devices are exported again, so it is tried again at the next reconnect or when the "
                "plugin next starts.")

    def _check_bridge_version(self) -> None:
        """Say once per connection streak if the running bridge node is behind (or ahead of) this release's pin.

        The bridge-node twin of the matter-server drift check (#75): upgrading the plugin never upgrades
        the bridge node — only the install menu item does — so a stale node otherwise looks healthy.
        Advisory only: a missing or unreadable version is a debug line, and nothing here can raise.
        """
        try:
            hello = getattr(self.client, "hello", None)
            raw = getattr(hello, "bridge_version", None)
            drift = bridge_agent.bridge_version_drift(raw)
            if drift is None:
                self._logger.debug("Matter bridge: could not read the bridge node's version (%r); "
                                   "the version check is skipped", raw)
                return
            running, pinned, status = drift
            if status == "current" or self._bridge_drift_reported:
                return
            self._bridge_drift_reported = True
            if status == "older":
                self._logger.warning(
                    "Matter bridge: the running bridge node is %s but this plugin release is built for %s; "
                    "upgrading the plugin does not upgrade the bridge node. Run Plugins ▸ Matter ▸ %s to "
                    "update it", running, pinned, bridge_agent.BRIDGE_INSTALL_MENU)
            else:
                self._logger.info(
                    "Matter bridge: the running bridge node is %s, ahead of %s, the version this plugin "
                    "release installs", running, pinned)
        except Exception:  # pylint: disable=broad-except
            self._logger.debug("Matter bridge: the bridge version check failed; skipped", exc_info=True)

    def _report_node_warnings(self, status) -> None:
        """Say what the node could not persist (§4.3 ``warnings``).

        The node writes to stdout and, in this milestone, is **started by hand**
        — so its stdout is a terminal that closed hours ago. A map it could not
        write, a commissioning witness it could not clear: those are precisely
        the faults E5 exists to make visible, and this is the only channel that
        reaches a user's Indigo log.

        When the node also sent ``failedEndpoints`` and :meth:`_apply_export_failures` handled
        every entry, its per-device ``export failed for device`` warnings are NOT repeated here.

        Latched per warning (issue #248): only warnings that were not in the previous
        report are said. A standing fault (a full disk does not un-fill) is said once
        per streak rather than once per 15s watchdog tick; a *new* fault appearing
        beside it is said immediately without repeating the standing one; one
        disappearing while others remain says nothing; and a warning that clears
        and later returns is new again (provided the plugin saw a report without it in
        between). An empty report empties the latch, and so does switching export off
        (:meth:`exports_changed`): that ends the session, so a fault still present after
        export is switched back on is said again. A reattach, a reconnect or a node
        restart does NOT reset it — a bouncing socket must not repeat a standing warning.
        """
        warnings = frozenset(getattr(status, "warnings", ()) or ())
        if (getattr(status, "failed_endpoints_sent", False) is True
                and self._failure_kind == FAILURES_COMPLETE):
            # #379: a node that sends ``failedEndpoints`` also writes one prefixed warning per
            # failure, for plugins that cannot read the list. This plugin says it better (device
            # name, what failed, whether the accessory is still published), so the prefixed ones
            # are dropped BEFORE the latch — but ONLY when `_apply_export_failures` (which callers
            # run first) fully handled this list: if it raised, or entries could not be read,
            # the node's own text is the only thing naming the failure and stays. The latch then
            # tracks only what is actually said.
            warnings = frozenset(
                warning for warning in warnings
                if not str(warning).startswith(bridge_protocol.FAILED_ENDPOINT_WARNING_PREFIX))
        if not warnings:
            self._node_warnings = frozenset()
            return
        new = warnings - self._node_warnings
        self._node_warnings = warnings
        for warning in sorted(new):
            self._logger.warning("Matter bridge: the bridge node reports — %s", warning)

    # ------------------------------------------------------------------
    # Export failures (§4.3 ``failedEndpoints``, issue #379)
    # ------------------------------------------------------------------
    def failures_for(self, device_id: Optional[int] = None,
                     published_as: Optional[str] = None) -> list:
        """The node's current failure entries about a device and/or an accessory identity.

        A snapshot read — no I/O. Matches an entry on EITHER key given: a migrate cares about
        the new identity AND the device's own (an old identity that would not close is
        reported under the device it was live under). Empty when the node sent nothing or
        nothing failed; it cannot tell those apart, which :meth:`failure_report_state` does.
        """
        with self._failure_lock:
            entries = list(self._export_failures.values())
        return [entry for entry in entries
                if (device_id is not None and getattr(entry, "indigo_device_id", None) == device_id)
                or (published_as is not None and getattr(entry, "published_as", None) == published_as)]

    def failure_report_state(self) -> str:
        """What the snapshot is worth: ``"complete"``, ``"incomplete"`` or ``"unsent"``.

        ``complete`` — the node sent the list and every entry was read and handled: an empty
        :meth:`failures_for` then really means "nothing failed". ``incomplete`` — the node sent
        it but some of it could not be read or handled, so absence proves nothing. ``unsent`` —
        an older node, or no reading at all right now (client gone, health unknown).
        """
        return self._failure_kind

    def export_failed_device_ids(self) -> frozenset:
        """Indigo device ids with a failure entry now (the export dialog's row marker)."""
        with self._failure_lock:
            entries = list(self._export_failures.values())
        return frozenset(getattr(entry, "indigo_device_id", None) for entry in entries)

    def _forget_failure_snapshot(self) -> None:
        """Drop the snapshot (NOT the said-latch): there is no current reading any more.

        Called wherever the client goes away or health is marked unknown, so the dialog marker
        and the retry gate never act on a reading that may be hours old. The latch stays, so the
        same standing failure is not announced again when the node comes back.
        """
        with self._failure_lock:
            self._export_failures = {}
            self._endpoint_device_ids = frozenset()
            self._failure_kind = FAILURES_UNSENT
            self._retry_dirty.clear()

    @staticmethod
    def _removal_verdict(status) -> tuple:
        """``(removals the node says failed, whether others cannot be confirmed)``.

        The second is true when the list had entries this plugin could not read, was not a list,
        or holds a stage it does not know (which could be a removal): then "no ``remove`` entry"
        proves nothing. ``(0, False)`` for a node that does not send the list — it fails the
        whole attach when a removal fails, so a successful answer from it really is a finished one.
        """
        if getattr(status, "failed_endpoints_sent", False) is not True:
            return 0, False
        entries = list(getattr(status, "failed_endpoints", None) or ())
        count = sum(1 for entry in entries if getattr(entry, "stage", None) == bridge_protocol.STAGE_REMOVE)
        unconfirmable = (int(getattr(status, "failed_endpoints_unreadable", 0) or 0) > 0
                         or getattr(status, "failed_endpoints_malformed", False) is True
                         or any(getattr(entry, "stage_known", True) is False for entry in entries))
        return count, unconfirmable

    @staticmethod
    def _un_export_stuck_text(count: int, unconfirmable: bool) -> str:
        """Why an un-export is not finished, for the warning (``count`` removals failed)."""
        if count and unconfirmable:
            return (f"the bridge node could not remove {count} accessory(ies), which are still in your "
                    "ecosystems, and some of its failure reports could not be read, so the plugin "
                    "could not confirm the rest")
        if count:
            return (f"the bridge node could not remove {count} accessory(ies), which are still in "
                    "your ecosystems")
        return ("the plugin could not confirm that every accessory was removed (some of the bridge "
                "node's failure reports could not be read)")

    def _failure_text(self, entry, lookup: bool = True) -> str:
        """One failure as a sentence: which device, what failed, where the accessory is now.

        ``lookup=False`` skips the Indigo device-name read (label only): the caller holds
        :attr:`_failure_lock` and Indigo IPC must not happen under it.
        """
        device_id = getattr(entry, "indigo_device_id", "?")
        name = ""
        try:
            device = self._device_getter(device_id) if lookup else None
            name = str(getattr(device, "name", "") or "")
        except Exception:  # pylint: disable=broad-except
            name = ""
        name = name or str(getattr(entry, "label", "") or "") or "unnamed device"
        stage = str(getattr(entry, "stage", "") or "")
        what = (FAILURE_STAGE_TEXT.get(stage) if getattr(entry, "stage_known", True) else None) or (
            f'failed (the bridge node reported a step, "{stage}", this plugin does not know)')
        where = ("It is still in your ecosystems." if getattr(entry, "live", False)
                 else "It is not in your ecosystems right now.")
        return (f'"{name}" (Indigo device {device_id}) {what}. {where} '
                f'The bridge node says: {getattr(entry, "reason", "") or "no reason given"}')

    def _removal_retry_note(self, entry) -> str:
        """For a ``remove`` entry: when that removal is tried again (said once, with its warning).

        A removal with no un-export debt is NOT retried by the 5-minute poll (that retries only a
        debt, and only while nothing is exported): it waits for the next reconnect or plugin start.
        Nothing is added while an un-export debt is owed: :meth:`_say_un_export_stuck` follows and
        says it. Indigo IPC (prefs): called outside :attr:`_failure_lock`."""
        if getattr(entry, "stage", "") != bridge_protocol.STAGE_REMOVE:
            return ""
        try:
            if self._pending_replace_all():
                return ""
            empty = len(self._store) == 0
        except Exception:  # pylint: disable=broad-except
            return ""       # a note must not lose the warning (or the batch) it belongs to
        if empty:
            return ""       # no client runs with nothing exported, so nothing would retry it: say nothing
        return (". It is not removed yet; other devices are still exported, so it is tried again at "
                "the next reconnect or when the plugin next starts.")

    def _apply_export_failures(self, status) -> bool:
        """Act on a status report's ``failedEndpoints`` (§4.3, issue #379). Never raises.

        **Returns whether the list was SENT and fully handled** — callers use that to decide
        whether the node's own prefixed warnings may be hidden (they may not when this failed or
        when entries were unreadable: those texts are then the only thing naming the failures).
        A diagnostic must not sink the attach path, so the body is guarded, but a swallowed
        exception is not silent: one latched WARNING per streak, the health count becomes
        "unknown" and the snapshot is dropped and marked incomplete.

        What it does when the node SENT the list (an absent key is an older node: "unknown", not
        "none failed"; the health device is told so and the latches are cleared):

        * keeps ``_export_failures`` (the snapshot the dialog, migrate and the state-push gate
          read) and the set of devices that have an endpoint, both under :attr:`_failure_lock`
          (this runs on the loop thread, from the poll, and on Indigo threads, from
          :meth:`reattach`);
        * says each failed accessory identity ONCE, latched on ``(stage, live)``;
        * says how many entries could not be read, once per count;
        * when a latched identity leaves the list: a ``remove`` entry means the accessory WAS
          removed (always said); anything else says "exported again" only if the device has an
          endpoint — an un-exported device drops its latch silently;
        * hands the health device the failed names (or "not known").
        """
        try:
            handled = self._apply_export_failures_unguarded(status)
        except Exception as exc:  # pylint: disable=broad-except
            self._forget_failure_snapshot()
            self._failure_kind = FAILURES_INCOMPLETE
            if not self._failure_handler_warned:
                self._failure_handler_warned = True
                self._logger.warning(
                    "Matter bridge: could not process the bridge node's export failure report (%s) "
                    "— failed devices may not be named in the log, and the Matter Bridge Health "
                    "device shows the export failure count as unknown until this clears.", exc)
            self._logger.debug("export failure report error", exc_info=True)
            try:
                self._health._apply_export_failures(None)  # pylint: disable=protected-access
            except Exception:  # pylint: disable=broad-except
                pass
            return False
        if handled:
            self._failure_handler_warned = False
        return handled

    def _apply_export_failures_unguarded(self, status) -> bool:
        if status is None:
            return False
        if getattr(status, "failed_endpoints_sent", False) is not True:
            self._forget_failure_snapshot()
            with self._failure_lock:
                self._failure_said.clear()
                self._failure_unreadable_said = 0
            self._health._apply_export_failures(None)  # pylint: disable=protected-access
            return False
        malformed = getattr(status, "failed_endpoints_malformed", False) is True
        current: dict[str, Any] = {}
        unreadable = int(getattr(status, "failed_endpoints_unreadable", 0) or 0)
        for entry in list(getattr(status, "failed_endpoints", None) or ()):
            device_id = getattr(entry, "indigo_device_id", None)
            if isinstance(device_id, bool) or not isinstance(device_id, int):
                unreadable += 1
                continue
            key = getattr(entry, "published_as", "") or f"device-{device_id}/{getattr(entry, 'stage', '')}"
            while key in current and not getattr(entry, "published_as", ""):
                key += "'"      # two identity-less entries for one device are two failures
            current[key] = entry
        present = frozenset(getattr(item, "indigo_device_id", None)
                            for item in list(getattr(status, "endpoints", None) or ()))
        failing_ids = {entry.indigo_device_id for entry in current.values()}
        # Device names are Indigo IPC: resolved BEFORE the lock is taken, and only for the entries
        # about to be said (new, or changed stage/live).
        with self._failure_lock:
            said_now = dict(self._failure_said)
        texts = {key: self._failure_text(entry) + self._removal_retry_note(entry)
                 for key, entry in current.items()
                 if said_now.get(key) is None or said_now[key][:2] != (entry.stage, entry.live)}
        with self._failure_lock:
            self._export_failures = current
            self._endpoint_device_ids = present
            self._failure_kind = (FAILURES_INCOMPLETE if unreadable or malformed
                                  else FAILURES_COMPLETE)
            for key, entry in current.items():
                sig = (entry.stage, entry.live)
                said = self._failure_said.get(key)
                if said is None or said[:2] != sig:
                    self._logger.warning("Matter bridge: export problem — %s",
                                         texts.get(key) or self._failure_text(entry, lookup=False))
                self._failure_said[key] = (entry.stage, entry.live, entry.indigo_device_id,
                                           getattr(entry, "label", ""))
            for key in [k for k in self._failure_said if k not in current]:
                stage, _live, device_id, label = self._failure_said.pop(key)
                who = f'"{label or "unnamed device"}" (Indigo device {device_id})'
                if stage == bridge_protocol.STAGE_REMOVE:
                    self._logger.info("Matter bridge: %s has now been removed from your ecosystems — "
                                      "the bridge node no longer reports a problem with it.", who)
                elif device_id in present:
                    self._logger.info("Matter bridge: %s is exported again — the bridge node no "
                                      "longer reports a problem with it.", who)
            for device_id in [d for d in self._retry_last if d not in failing_ids]:
                self._retry_last.pop(device_id, None)
            # A failure first seen now has just been tried by the attach itself: the background
            # retry's clock starts here, not at the epoch. (A separate dict: seeding `_retry_last`
            # would rate-limit the first state-change retry.)
            self._failure_seen = {d: t for d, t in self._failure_seen.items() if d in failing_ids}
            for device_id in failing_ids:
                self._failure_seen.setdefault(device_id, self._now())
            self._retry_warned = {k for k in self._retry_warned if k[0] in failing_ids}
            if unreadable != self._failure_unreadable_said:
                self._failure_unreadable_said = unreadable
                if unreadable:
                    self._logger.warning(
                        "Matter bridge: the bridge node sent %d export failure report(s) this plugin "
                        "could not read, so some failed devices may not be named here. Updating the "
                        "plugin or the bridge node so their versions match may fix it.", unreadable)
            names = sorted(str(getattr(e, "label", "") or f"device {e.indigo_device_id}")
                           for e in current.values())
        # Outside the lock: the health write is Indigo IPC. A list that was not a list at all
        # says nothing about how many failed, so it is "unknown", never a count of 1.
        self._health._apply_export_failures(  # pylint: disable=protected-access
            None if malformed else names, unreadable=unreadable)
        return True

    def _failed_without_endpoint(self, device_id: int) -> bool:
        """True when a ``create``/``recreate`` failure is recorded for this device and no endpoint
        exists for it: the only state in which an ``upsert_endpoint`` can help.

        A ``rekey`` entry under a device means the node refuses a plain upsert for it
        (``role_change``) and records nothing, and a ``state``/``update``/``remove`` entry means
        an endpoint exists or is being closed; none of those is a retry.
        """
        with self._failure_lock:
            if not self._export_failures or device_id in self._endpoint_device_ids:
                return False
            return any(getattr(entry, "indigo_device_id", None) == device_id
                       and getattr(entry, "stage", None) in RETRYABLE_FAILURE_STAGES
                       for entry in self._export_failures.values())

    def _note_upserted(self, device_id: int, spec) -> None:
        """An ``upsert_endpoint`` just succeeded: the device has an endpoint and the identity it
        touched is no longer failed. Updated locally so the very next state change takes the
        ordinary ``set_state`` path instead of waiting up to a poll for the snapshot (the node
        clears the entry itself on a successful upsert; the next status read confirms)."""
        identity = getattr(spec, "published_as", None)
        with self._failure_lock:
            self._endpoint_device_ids = self._endpoint_device_ids | {device_id}
            self._export_failures = {
                key: entry for key, entry in self._export_failures.items()
                if getattr(entry, "published_as", None) != identity}

    def _note_removed(self, device_id: int) -> None:
        """A ``remove_endpoint`` just succeeded: the node cleared this device's entries."""
        with self._failure_lock:
            self._endpoint_device_ids = self._endpoint_device_ids - {device_id}
            self._export_failures = {
                key: entry for key, entry in self._export_failures.items()
                if getattr(entry, "indigo_device_id", None) != device_id}

    def _spec_for_device(self, device_id: int) -> Optional[EndpointSpec]:
        """The device's CURRENT spec from the store entry, or ``None``. Blocking Indigo IPC.

        **Clears the dirty mark BEFORE reading the device**, so a change that lands during or
        after the read stays dirty and gets its follow-up; clearing later (once the coroutine
        starts) would erase a change the spec does not contain.
        """
        with self._failure_lock:
            self._retry_dirty.discard(device_id)
        entry = self._store.get(device_id)
        return self._spec_for(entry) if entry is not None else None

    def _retry_failed_export(self, client, device_id: int, *, background: bool = False) -> None:
        """Re-send one failed device's full spec instead of a state push (#379).

        Two entry points. A device change (Indigo's thread, ``background=False``): at most one
        per device per :data:`EXPORT_RETRY_INTERVAL` and one in flight; the spec is built here,
        on that thread. The status poll (loop thread, ``background=True``, already gated by
        :meth:`_retry_due_failures`): the spec is built in an EXECUTOR, never on the loop, and the
        poll's own clock is stamped even when no spec can be built, so an unbuildable device is
        attempted once per interval and not at every poll.

        **No change is lost while a retry is rate-limited or in flight:** the change is only
        skipped, the spec a retry sends is built from the device's state AT THAT MOMENT, and a
        change that arrives after the spec was built but before the retry lands marks the device
        dirty so a second upsert (built fresh, in an executor) follows the success. The result is
        read back with ``get_status`` (the upsert answers only an endpoint number). A failure is a
        warning once per (device, error code) streak unless it is the node's own recorded
        ``internal`` failure, which was already said.
        """
        now = self._now()
        with self._failure_lock:
            last = self._retry_last.get(device_id)
            if device_id in self._retry_inflight or (
                    not background and last is not None and now - last < EXPORT_RETRY_INTERVAL):
                if not background:
                    self._retry_dirty.add(device_id)
                return
            self._retry_inflight.add(device_id)
            if background:
                self._retry_last[device_id] = now

        def _release() -> None:
            with self._failure_lock:
                self._retry_inflight.discard(device_id)

        if background:
            async def _build_then_retry() -> None:
                try:
                    spec = await asyncio.get_running_loop().run_in_executor(
                        None, self._spec_for_device, device_id)
                except Exception as exc:  # pylint: disable=broad-except
                    self._logger.debug("Matter bridge: could not build the retry spec for device "
                                       "%s (%s)", device_id, exc)
                    spec = None
                if spec is None:
                    _release()
                    return
                await self._retry_with_spec(client, device_id, spec)

            if not self._fire(_build_then_retry(), f"retry of the export of dev {device_id}"):
                _release()
            return
        try:
            spec = self._spec_for_device(device_id)
        except BaseException:
            _release()                      # never leave the device marked in flight
            raise
        if spec is None:
            _release()
            return
        with self._failure_lock:
            self._retry_last[device_id] = now
        if not self._fire(self._retry_with_spec(client, device_id, spec),
                          f"retry of the export of dev {device_id}"):
            _release()

    async def _retry_with_spec(self, client, device_id: int, spec) -> None:
        """Send one retry upsert, read the status back, and follow a dirty device with a fresh one.

        Known gap (left, see review): the follow-up spec is built in an executor (state X1). If
        the device changes to X2 before that upsert frame is sent, ``device_updated`` has already
        sent ``set_state(X2)`` (the endpoint exists by then) and the follow-up ``upsert(X1)``
        lands after it, leaving the node on X1 while ``_pushed`` says X2 until the next change.
        """
        try:
            if self._store.get(device_id) is None:
                return          # un-exported since the spec was built: do not re-create it
            await client.upsert_endpoint(spec)
            self._note_upserted(device_id, spec)
            with self._failure_lock:
                self._retry_warned = {k for k in self._retry_warned if k[0] != device_id}
            await self._refresh_export_failures(client)
            with self._failure_lock:
                dirty = device_id in self._retry_dirty
                self._retry_dirty.discard(device_id)
            if dirty:
                fresh = await asyncio.get_running_loop().run_in_executor(
                    None, self._spec_for_device, device_id)
                if fresh is not None and self._store.get(device_id) is not None:
                    await client.upsert_endpoint(fresh)
                    self._note_upserted(device_id, fresh)
        except Exception as exc:  # pylint: disable=broad-except
            self._pushed.pop(device_id, None)
            self._note_retry_failure(device_id, exc)
        finally:
            with self._failure_lock:
                self._retry_inflight.discard(device_id)

    def _retry_due_failures(self, client) -> None:
        """Retry failed-without-endpoint devices from the status poll, with no device change (#379).

        Two reasons, so a quiet device cannot stay missing for ever:

        * a state change was DROPPED by the 60 s rate limit or an in-flight retry (the device is
          dirty): once the window has passed, exactly one retry follows, built from the CURRENT
          state;
        * nothing changed at all: every :data:`EXPORT_BACKGROUND_RETRY_INTERVAL` (5 minutes),
          because the node's failure may have been transient.

        Runs on the loop thread but never touches Indigo there: the spec is built in an executor
        (:meth:`_retry_failed_export`, ``background=True``), which also stamps this device's clock
        so one that cannot be built is attempted once per interval, not at every poll.
        """
        now = self._now()
        with self._failure_lock:
            due = []
            for entry in self._export_failures.values():
                device_id = getattr(entry, "indigo_device_id", None)
                if (getattr(entry, "stage", None) not in RETRYABLE_FAILURE_STAGES
                        or device_id in self._endpoint_device_ids or device_id in due
                        or device_id in self._retry_inflight):
                    continue
                last = self._retry_last.get(device_id)
                waited = now - (last if last is not None else self._failure_seen.get(device_id, now))
                if waited >= EXPORT_BACKGROUND_RETRY_INTERVAL or (
                        device_id in self._retry_dirty and waited >= EXPORT_RETRY_INTERVAL):
                    due.append(device_id)
        for device_id in due:
            self._retry_failed_export(client, device_id, background=True)

    def _note_retry_failure(self, device_id: int, exc: Exception) -> None:
        """Say why a retry failed — unless it is the node's recorded ``internal`` failure."""
        code = getattr(exc, "code", None) or type(exc).__name__
        if code == bridge_protocol.ERR_INTERNAL:
            self._logger.debug("Matter bridge: retrying the export of device %s failed (%s)",
                               device_id, exc)
            return
        with self._failure_lock:
            if (device_id, code) in self._retry_warned:
                return
            self._retry_warned.add((device_id, code))
        self._logger.warning(
            "Matter bridge: retrying the export of device %s failed (%s: %s). It is tried again "
            "when the device next changes, at most once a minute.", device_id, code, exc)

    async def _refresh_export_failures(self, client) -> None:
        """Read the node's status back and apply its failure list (never raises)."""
        try:
            status = await client.get_status()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.debug("Matter bridge: could not read the status back (%s)", exc)
            return
        self._apply_export_failures(status)

    def _retry_stuck_un_export(self, client) -> None:
        """Re-send the empty ``replace_all`` attach for an un-export the node could not finish (#379).

        **Deliberately narrow: only while nothing is exported.** An un-export the node could not
        finish (a ``remove`` failure, or reports the plugin could not read) leaves its debt in
        prefs, but on a healthy socket nothing else would ever attach again. With an EMPTY store
        the retry has nothing to build and nothing wanted to lose: it sends ``[]`` with the
        ``replace_all`` intent, which is exactly the truth. With devices exported the retry would
        need a spec list built off-thread and sent while upserts, removals and migrates continue,
        and a list that is stale or incomplete (an Indigo lookup hiccup, a device un-exported
        meanwhile) sent with ``replace_all`` removes accessories the store holds; so that case is
        NOT retried here — the debt stays and the next reconnect (which builds and sends in one
        step) or plugin start retries it, and the warning says so.

        Safety with an empty store (PROVEN, traced to the socket write and the node's message
        chain): the store is re-read immediately before the frame is written, with no await
        between the check and the websocket ``send`` (so no other coroutine runs first), and the
        node applies frames in receipt order (``ws-server.ts`` chains them), so any export written earlier
        makes this skip; one written later puts its ``upsert_endpoint`` frame AFTER this attach,
        and frames are applied in receipt order (§1), so the node ends up holding it. Skipped
        while a :meth:`reattach` or the mid-session un-export is in flight. At most one per
        :data:`UN_EXPORT_RETRY_INTERVAL`, one in flight, and it does NOT go through
        :meth:`_on_attached`: a periodic retry is not a reconnect and must not reset its latches.
        """
        if not self._debt_stuck or self.client is not client:
            return
        if not self._pending_replace_all():
            self._debt_stuck = False
            self._debt_stuck_said = None
            return
        said = self._debt_stuck_said
        if said is not None and said[2] != self._un_export_mode():
            self._say_un_export_stuck(said[0], said[1])    # devices exported (or gone) since
        if len(self._store) or self._un_exporting or self._reattaching:
            return
        now = self._now()
        if self._debt_retry_inflight or (
                self._debt_retry_last is not None
                and now - self._debt_retry_last < UN_EXPORT_RETRY_INTERVAL):
            return
        self._debt_retry_last = now
        self._debt_retry_inflight = True

        async def _retry() -> None:
            try:
                if len(self._store) or self.client is not client or self._reattaching:
                    return                      # an export appeared: not ours to remove
                status = await client.attach(
                    [], replace_all=True, timeout=attach_timeout_for(self._pending_replace_all()))
                self._apply_export_failures(status)
                self._report_node_warnings(status)
                self._settle_un_export(status)
                self._debt_retry_warned = False
            except Exception as exc:  # pylint: disable=broad-except
                if not self._debt_retry_warned:
                    self._debt_retry_warned = True
                    self._logger.warning(
                        "Matter bridge: the retry of the unfinished un-export failed (%s); it is "
                        "tried again in about %d minutes.", exc, int(UN_EXPORT_RETRY_INTERVAL // 60))
            finally:
                self._debt_retry_inflight = False

        if not self._fire(_retry(), "retrying the unfinished un-export"):
            self._debt_retry_inflight = False

    def _node_is_older_than_failure_reporting(self) -> Optional[str]:
        """The running bridge node's version when it is OLDER than the first release that
        reports failures per device (0.19.0), else ``None`` — including when it cannot be told
        (no hello yet, an unparseable version): "older" is only claimed when it is known.
        """
        try:
            raw = getattr(getattr(self.client, "hello", None), "bridge_version", None)
            if not isinstance(raw, str):
                return None
            # A pre-release OF 0.19.0 (``0.19.0-rc.1``) already has the behaviour: compare the
            # numeric part only, so it is never called older than the version it is a build of.
            numeric = raw.strip().split("+", 1)[0].split("-", 1)[0]
            verdict = compare_versions(numeric, bridge_protocol.FAILED_ENDPOINTS_MIN_NODE_VERSION)
            return raw.strip() if verdict == "older" else None
        except Exception:  # pylint: disable=broad-except
            return None

    def _older_node_note(self) -> str:
        """The sentence about a bridge node older than 0.19.0, or ``""`` when that is not known.

        The Install/update menu is offered only when this plugin release actually installs a node
        that carries on past one bad device (its pin is >= 0.19.0); before that the menu would
        reinstall the same version, so the text says such a node is not available yet.
        """
        older = self._node_is_older_than_failure_reporting()
        if older is None:
            return ""
        note = (f" The bridge node is version {older}; bridge nodes before "
                f"{bridge_protocol.FAILED_ENDPOINTS_MIN_NODE_VERSION} stop at the first device they "
                "cannot build")
        pinned = bridge_agent.DEFAULT_INSTALL_SPEC.split("@", 1)[-1]
        if compare_versions(pinned, bridge_protocol.FAILED_ENDPOINTS_MIN_NODE_VERSION) in (
                "current", "newer"):
            return (note + f", and updating it (Plugins ▸ Matter ▸ {bridge_agent.BRIDGE_INSTALL_MENU}) "
                    "makes it carry on past one bad device and name it.")
        return note + ", and a bridge node that carries on past one bad device is not available yet."

    def _on_attach_refused(self, code: str, details: str) -> None:
        """Surface a refusal with its remedy. The client has already triaged it.

        Terminal refusals (:data:`bridge_client.TERMINAL_ATTACH_ERRORS`) are
        said every time: each one is a distinct decision the node made and the
        client either halts or parks in recovery, so there is no loop to
        throttle. Everything else is retried on the ordinary backoff and will
        refuse again in ~30s, forever — so those get the same once-per-streak
        latch as ``_on_unreachable``, cleared by the attach that eventually
        succeeds.

        **Closes the expected-restart window first, on every path** (#340
        review). Reaching here means the node opened the socket and said no —
        it is UP. An open window would then have the plugin logging "the bridge
        node is restarting; reconnecting…" over a node that is running and
        refusing, with the per-attempt reasons demoted to debug, for the rest of
        the window. A peer that answers is the opposite of the premise the
        window rests on, and a failed *update* is exactly when a refusal is most
        likely to be the thing the user needs to read.
        """
        self.cancel_expected_restart()
        self._clear_stopped_by_user()     # a refusal is an answer: the node is up (#342)
        # Name a stale node even though it never attaches (the version check otherwise only
        # runs after a successful attach). Safe here: it reads `client.hello` through getattr
        # and swallows everything, so a refusal before any hello costs one debug line.
        self._check_bridge_version()
        older_note = self._older_node_note()
        if code == bridge_protocol.ERR_ENDPOINT_MAP_INVALID:
            # One code, two opposite remedies — see REFUSE_IDENTITY_UNREADABLE.
            # This branch used to hard-code the map wording for both, so a user
            # whose identity.json was unreadable was sent to a rebuild the node
            # refuses by design, and told it would duplicate their accessories
            # on the way.
            if bridge_protocol.REFUSE_IDENTITY_UNREADABLE in details:
                self._logger.error(
                    "Matter bridge: the bridge node is serving NOTHING because its identity file "
                    "is unreadable (%s). Rebuilding the endpoint map will NOT fix this and the "
                    "node refuses to try — the unusable file was moved aside as "
                    "identity.json.unreadable-<timestamp> in the bridge storage folder. Restore "
                    "or repair it and restart the bridge node. Deleting it instead starts a "
                    "brand-new bridge, which every paired ecosystem sees as a different device.",
                    details)
                return
            self._logger.error(
                "Matter bridge: the bridge node is serving NOTHING because its endpoint-number "
                "map is unreadable (%s). Nothing will be exported until it is rebuilt (Plugins "
                "▸ Matter ▸ Rebuild Matter Endpoint Map…). The rebuild renumbers nothing: if "
                "only the map file was damaged no paired ecosystem will see any change, and if "
                "the bridge's Matter storage was lost the duplication has already happened.",
                details)
            return
        if code not in TERMINAL_ATTACH_ERRORS:
            if self._refusal_reported == code:
                return
            self._refusal_reported = code
        if bridge_protocol.STATE_NOT_APPLIED_PHRASE in str(details):
            # #355: the node added the endpoint, THEN failed applying its states, and
            # does not roll the endpoint back, so a claim that nothing is exported would be
            # false — the accessory may be live in every ecosystem, showing stale state.
            self._logger.error(
                "Matter bridge: the bridge node's attach failed part-way (%s: %s). The accessory may "
                "be live in your ecosystems showing STALE state, and the rest of the export was not "
                "applied; the plugin will reconnect and push the state again.%s",
                code, details, older_note)
            return
        if code == bridge_protocol.ERR_INTERNAL:
            # The only code that can be a mid-reconcile stop: a node that stops at the first
            # device it cannot build (every release before 0.19.0) has already added the devices
            # before it, and those stay. Every other refusal is raised BEFORE anything is mutated
            # (version, malformed args, unknown role, duplicates, mass-removal guard, not started),
            # so it says nothing about partial application.
            self._logger.error(
                "Matter bridge: the bridge node refused the connection (%s: %s). The export list "
                "may be only partly applied: accessories added before the failure are still there "
                "and the rest were not applied. No state updates reach your ecosystems until this "
                "is fixed.%s", code, details, older_note)
            return
        self._logger.error("Matter bridge: the bridge node refused the connection (%s: %s). "
                           "No state updates reach your ecosystems until this is fixed.", code, details)

    def _on_version_skew(self, hello) -> None:
        self._logger.error(
            "Matter bridge: the bridge node speaks protocol version %s, this plugin speaks %s "
            "(node %s). Export is STOPPED and pairings are untouched — this plugin needs the "
            "paired bridge-node release; install it with Plugins ▸ Matter ▸ Install/update the "
            "Matter bridge once it is available. Restarting the agent alone relaunches the same "
            "node.",
            hello.protocol_version, bridge_protocol.PROTOCOL_VERSION, hello.bridge_version)

    def _on_drift_detected(self, drift: list) -> None:
        """Report a drift SET once, however many times the node re-reports it.

        Drift is by design never repaired, so it is re-detected by every attach
        and every upsert for as long as it lasts. Unlatched, the one error that
        names the problem is buried under its own repetitions. Latched on the
        set, so a device joining the drift is still news.

        Since bridge-node 0.8.0 (issue #140) a ``factory_reset
        preserveEndpointNumbers: true`` no longer lands here at all: the NODE
        voids its own witness at reset time and silently adopts the renumbering
        the reset itself causes, because matter.js's allocation was erased
        along with the fabrics and no paired ecosystem could still be holding
        the old numbers. Anything that DOES reach this handler from a >=0.8.0
        node is therefore not the reset renumbering — it is the bridge's
        storage changing for some other reason, which is exactly the anomaly
        this detector exists to catch. The adoption lives node-side, which is
        why the message below names the bridge-node version, not the plugin's:
        a new plugin driving an old node still gets reset drift here, and
        claiming it away would be #132's mistake over again.
        """
        seen = frozenset((d.unique_id, d.expected, d.actual) for d in drift)
        if seen == self._drift_reported:
            return
        self._drift_reported = seen
        self._logger.error(
            "Matter bridge: endpoint-number DRIFT detected — %s. Exported accessories may have "
            "swapped identities in paired ecosystems. Bridge nodes 0.8.0 and newer adopt a "
            "factory reset's own renumbering automatically, so on a current node persistent "
            "drift means the bridge's storage changed OUTSIDE any reset — treat it as a real "
            "anomaly; there is deliberately no dismiss.",
            ", ".join(f"{d.unique_id}: expected {d.expected}, got {d.actual}" for d in drift))

    # ------------------------------------------------------------------
    # §5 pairing activity — the events that make the bridge's own state visible
    # ------------------------------------------------------------------
    # `_on_fabrics_changed` moved to `bridge_health.BridgeHealthReporter`
    # (refactor B2) — `start()` wires `self._health._on_fabrics_changed`
    # directly as the client's `on_fabrics_changed` callback.
    def _on_commissioned(self) -> None:
        """First fabric (§5 ``commissioned``) — a transition, not a repeat."""
        self._logger.info(
            "Matter bridge: the Matter bridge has been PAIRED for the first time. Exported "
            "accessories should now appear in that ecosystem. To add a second ecosystem, use "
            "Plugins ▸ Matter ▸ Pair Matter Bridge… — the original pairing code no longer works.")

    def _on_decommissioned(self) -> None:
        """Last fabric gone (§5 ``decommissioned``).

        Worth a warning rather than an info: the fabric set emptying makes
        matter.js factory-reset itself, so every exported accessory has just
        disappeared from everywhere — and if the user did not do it deliberately
        (an ecosystem removed *us*), this line is the only notice they get.
        """
        self.fabrics = []
        self.window_expires_at = None
        self._logger.warning(
            "Matter bridge: the Matter bridge is no longer paired with ANY ecosystem. Every "
            "exported accessory has gone with the last fabric. Indigo devices are unaffected; "
            "use Plugins ▸ Matter ▸ Pair Matter Bridge… to pair it again.")

    def _on_window_closed(self, reason: str) -> None:
        """The commissioning window ended (§5 ``window_closed``)."""
        self.window_expires_at = None
        if reason == "commissioned":
            self._logger.info("Matter bridge: the pairing window closed — an ecosystem completed "
                              "commissioning.")
            return
        self._logger.info(
            "Matter bridge: the pairing window has expired without an ecosystem completing "
            "commissioning. Open a new one with Plugins ▸ Matter ▸ Pair Matter Bridge… — the "
            "code it showed is now dead.")

    def note_window_opened(self, expires_at: str) -> None:
        """Record a window the pairing menu just opened, for the §5.5 readout."""
        self.window_expires_at = expires_at

    async def _refresh_pairing_window(self) -> None:
        """Re-derive :attr:`window_expires_at` from the node (§3.7).

        The node is the only thing that knows; the plugin's copy is a cache with
        two failure directions (see the caller in :meth:`_on_attached`). Silent
        on failure at anything above debug: this is a config-dialog readout, and
        a warning about one would out-shout the outage that caused it.
        """
        client = self.client
        if client is None:
            return
        try:
            pairing = await client.get_pairing()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.debug("Matter bridge: could not read the pairing window (%s)", exc)
            return
        self.window_expires_at = pairing.window_expires_at if pairing.window_open else None

    def note_fabrics(self, fabrics: list) -> None:
        """Replace the cached fabric set from a fresh authoritative read.

        Delegates to :class:`bridge_health.BridgeHealthReporter` (refactor
        B2) — kept as a one-line forward here because
        ``pairing_menu_mixin.py`` calls ``bridge.note_fabrics(...)`` directly.
        """
        self._health.note_fabrics(fabrics)

    def expect_restart(self) -> None:
        """Open the window during which an outage is a restart, not a failure (#340).

        Called by the install/update path **before the plist is rewritten**, not
        merely before ``restart()`` — see :meth:`bridge_agent_menu_mixin.
        BridgeAgentMenuMixin._install_bridge_node` for the measurement that
        settles the ordering. Length and clock choice: see
        :data:`EXPECTED_RESTART_WINDOW`.

        The window is a claim that a bounce is in flight, so anything that
        disproves the claim closes it: an attach (:meth:`_on_attached`), a
        refusal (:meth:`_on_attach_refused` — a node that answers is up), a stop
        (:meth:`stop`), and the install path's own failure branches. Expiry is
        the backstop for none of those happening at all.
        """
        self._clear_stopped_by_user()   # a start is being ordered (#342)
        self._restart_expected_until = self._now() + EXPECTED_RESTART_WINDOW
        self._restart_notice_shown = False

    def cancel_expected_restart(self) -> None:
        """Close the window early, because the restart did NOT happen.

        Every failure branch of the install path calls this. A window left armed
        over a bridge that never came back is the one way this feature could
        cost a user a real diagnosis: it would buy the dead node 30 seconds of
        silence at exactly the moment the error log has something to say.
        """
        self._restart_expected_until = 0.0
        self._restart_notice_shown = False

    def _restart_expected(self) -> bool:  # noqa: D401
        """Whether a restart we ordered is still expected to be in progress.

        Also handed to the client as its ``outage_expected`` seam, so the
        per-attempt reconnect warnings and this class's diagnostic answer to one
        window rather than two copies of it.
        """
        return self._stopped_by_user or self._now() < self._restart_expected_until

    def _on_unreachable(self, attempts: int) -> None:
        """The node is not answering — and since E7 the agent is asked why.

        The diagnosis matters more here than for the controller, because the
        bridge agent is started and stopped by the allow-list rather than at
        plugin startup: "not running" can mean launchd never got it up, that it
        is crash-looping on a bound Matter port, or that its package was never
        installed. All three present identically at the socket as "connection
        refused". The seam returns the agent's own error-log tail; a failure
        inside it is contained there and costs only the extra sentence.

        **Unless we are the reason it is quiet** (#340). Inside the window
        :meth:`expect_restart` opens, this says one line and DEFERS — the
        controller-side wording is deliberate and this is its twin: the client's
        latch is re-armed (when there is a client to re-arm — this fires from a
        client's own failure path, so in practice there always is) so a node
        that never comes back still surfaces its real error on a later cycle,
        past the window. Dropping the diagnostic
        instead would mean an update that broke the node reported nothing at
        all, which is strictly worse than the noise being fixed here.

        The error-log tail is the specific thing worth not printing during a
        planned bounce: it is appended to and never truncated, so what it offers
        as evidence of "the node is down right now" can be — and in the issue's
        log was — a crash-loop from eight days earlier.
        """
        if self._stopped_by_user:
            if not self._stopped_notice_shown:
                self._stopped_notice_shown = True
                self._logger.info(
                    "Matter bridge: the bridge node was stopped from the Plugins ▸ Matter menu "
                    "and has not been restarted, so exported accessories show as unavailable. "
                    "Changing an export, reloading the plugin, or running Plugins ▸ Matter ▸ "
                    "Install/update the Matter bridge will bring it back.")
            # Defer, never drop (see the expected-restart branch below): the client
            # latches this hook once per streak, and the latch can clear before the
            # streak ends (Install/update), when the real diagnosis must still arrive.
            if self.client is not None:
                self.client.rearm_failure_diagnostic()
            return
        if self._restart_expected():
            if not self._restart_notice_shown:
                self._restart_notice_shown = True
                # "expecting … to restart", not "is restarting": on the
                # fresh-bootstrap path the install never called restart() at all
                # — it handed launchd a new plist — so nothing here has
                # confirmed anything came up. Claiming it did would be the same
                # class of unverified assertion the poke messages avoid.
                self._logger.info(
                    "Matter bridge: expecting the bridge node to restart; reconnecting…")
            client = self.client
            if client is not None:
                client.rearm_failure_diagnostic()
            else:
                # The deferral leg, skipped. Safe TODAY only because every path
                # that nulls `self.client` (stop, _stop_soon,
                # _replace_all_then_stop, revive_after_install) also discards
                # that client, so the un-rearmed latch dies with it — but the
                # invariant is nowhere else written down, and a future "park the
                # client without discarding it" would turn this into the silent
                # 30s swallow the rearm exists to prevent. Said out loud so it
                # is a traceable skip rather than an invisible one.
                self._logger.debug(
                    "Matter bridge: expected-restart deferral had no client to re-arm; "
                    "the diagnostic for this streak is lost with the client that raised it")
            return
        if self._unreachable_reported:
            return
        self._unreachable_reported = True
        self._bridge_drift_reported = False   # the outage ends the streak: the next attach says it again
        dropped_after = getattr(self.client, "dropped_after", None)
        if isinstance(dropped_after, (int, float)):
            # It answered every cycle (hello, attach) and then dropped: "not
            # responding" would be wrong, and the node being installed is not in doubt.
            self._logger.warning(
                "Matter bridge: the bridge node keeps dropping the connection within %d s of "
                "connecting (%d times in a row). Indigo devices and inbound Matter control are "
                "unaffected; exported accessories will show as unavailable.%s",
                MIN_HEALTHY_UPTIME, attempts, self._agent_diagnosis())
            return
        self._logger.warning(
            "Matter bridge: the bridge node is not responding after %d attempts on port %s. "
            "Indigo devices and inbound Matter control are unaffected; exported accessories "
            "will show as unavailable.%s",
            attempts,
            str(self._prefs_getter().get(bridge_protocol.PREF_WS_PORT)
                or bridge_protocol.DEFAULT_WS_PORT),
            self._agent_diagnosis())

    def _agent_diagnosis(self) -> str:
        """Ask the agent seam why the node is quiet. Never raises; may be empty."""
        if self._agent_diagnose is None:
            return ""
        try:
            detail = self._agent_diagnose()
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.debug("Matter bridge: the bridge agent diagnostic failed (%s)", exc)
            return ""
        return f" {detail}" if detail else ""

    # ------------------------------------------------------------------
    # Watchdog
    # ------------------------------------------------------------------
    def health_tick(self) -> None:
        """One watchdog pass: read client state, log, and poll the node (§4.3).

        Delegates to :class:`bridge_health.BridgeHealthReporter` (refactor
        B2) — kept as a one-line forward here because ``plugin.py`` calls
        ``self.export_bridge.health_tick()`` directly. See
        :meth:`bridge_health.BridgeHealthReporter.health_tick` for the full
        reasoning (why the poll matters, why each branch is latched).
        """
        self._health.health_tick()

    def _poll_node_status(self, client) -> None:
        """Ask the node how it is, and say what it answers (§3.6 → §4.3).

        Only while attached: the recovery and halted states return above, and in
        both of them the node has already said the one thing that matters, at
        error level, through :meth:`_on_attach_refused`.

        The answer is handled in the coroutine rather than by awaiting it here,
        because this runs on Indigo's watchdog thread and nothing on that thread
        may block on the node (the whole reason ``health_tick`` was "no I/O").
        A failed poll is not itself news at the log level — the socket being
        gone is what ``_disconnect_ticks`` is for — so it goes to debug and the
        next tick tries again. But it IS news to the health device (review
        finding 2): ``client.attached`` stays true for a wedged node whose
        socket is up but whose responses simply stop coming, which
        ``_disconnect_ticks`` never sees at all — so after
        :data:`HEALTH_POLL_FAIL_TICKS` consecutive failures the device is
        marked unknown rather than left on a stale reading indefinitely.
        """
        async def _poll() -> None:
            try:
                status = await client.get_status()
            except Exception as exc:  # pylint: disable=broad-except
                self._logger.debug("Matter bridge: status poll failed (%s)", exc)
                self._poll_fail_ticks += 1
                if self._poll_fail_ticks >= HEALTH_POLL_FAIL_TICKS:
                    self._health._mark_health_unknown()  # pylint: disable=protected-access
                return
            self._poll_fail_ticks = 0
            self._apply_export_failures(status)
            self._report_node_warnings(status)
            self._retry_due_failures(client)
            self._retry_stuck_un_export(client)
            self._health._apply_subscription_churn(  # pylint: disable=protected-access
                getattr(status, "subscription_churn", None), getattr(status, "fabrics", None))
            self._health._apply_session_hygiene(  # pylint: disable=protected-access
                getattr(status, "session_hygiene", None))

        self._fire(_poll(), "the bridge node status poll")

    def _check_command_queue(self) -> None:
        """Say once when §5 dispatches are stacking up on the single worker.

        The gap between submitted and completed IS the queue depth, and a
        growing one is the only symptom of a wedged ``indigo.*`` call: every
        command still arrives, nothing raises, and the house simply stops
        responding to the Home app. Once per streak, cleared when it drains.
        """
        outstanding = self._submitted - self._completed
        if outstanding < COMMAND_QUEUE_WARN:
            self._queue_warned = False
            return
        if self._queue_warned:
            return
        self._queue_warned = True
        self._logger.warning(
            "Matter bridge: %d ecosystem command(s) are queued on the command worker and not "
            "completing. They run one at a time, so something at the front is not returning — "
            "the timeout line above names it.", outstanding)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _fire(self, coro, what: str, lost: str = "") -> bool:
        """Schedule ``coro`` on the loop and never wait for it.

        Returns whether it was scheduled — the un-export path needs to know,
        because its own ``finally`` is what releases the gate on :meth:`start`.

        The result is still collected by a done-callback: a ``set_state`` that
        failed looks exactly like "the ecosystem is showing stale state", so it
        must never be silent (§3.4). An un-retrieved future would swallow it.

        ``lost`` names the standing consequence of the coroutine never running
        at all, and its presence is what promotes a scheduling failure from
        debug to warning. Most callers have none: a dropped ``set_state`` or
        ``upsert_endpoint`` is re-delivered by the next attach, so the loop
        being down is a transient the system already recovers from. The run
        loop and the un-export have no such backstop — if those are never
        scheduled, nothing later puts them right.
        """
        try:
            future = self._runtime.submit(coro)
        except Exception as exc:  # pylint: disable=broad-except
            coro.close()
            if lost:
                self._logger.warning("Matter bridge: could not schedule %s (%s) — %s.",
                                     what, exc, lost)
            else:
                self._logger.debug("Matter bridge: could not schedule %s (%s)", what, exc)
            return False
        future.add_done_callback(lambda fut: self._log_future(fut, what))
        return True

    def _log_future(self, future, what: str) -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is None:
            return
        if what.startswith("upsert_endpoint"):
            # The spec built for this upsert seeded `_pushed` as if it had landed; it did not,
            # so forget it and the next diff re-sends the full state rather than a delta.
            found = re.search(r"\bdev (\d+)", what)
            if found:
                self._pushed.pop(int(found.group(1)), None)
            if bridge_protocol.STATE_NOT_APPLIED_PHRASE in str(exc):
                # #355: the endpoint WAS created; only its state did not land.
                self._logger.warning(
                    "Matter bridge: %s failed — %s. The accessory may be live in your ecosystems "
                    "showing stale state; the state is re-sent at the next change or reconnect/attach.",
                    what, exc)
            else:
                # Names the consequence, not just the failure, and only what is true of THIS
                # failure: see :meth:`_upsert_failure_tail`.
                self._logger.warning("Matter bridge: %s failed — %s. %s", what, exc,
                                     self._upsert_failure_tail(what, exc))
        elif what.startswith("identity change"):
            # Worse than the above, and worth its own sentence: `replace()`
            # removes BEFORE it adds, so a failure anywhere in that coroutine
            # may leave the old accessory already gone from every ecosystem
            # with nothing in its place.
            self._logger.warning(
                "Matter bridge: %s failed — %s. The OLD accessory may already have been removed "
                "from your ecosystems with no replacement added; it returns at the next "
                "reconnect/attach.", what, exc)
        elif what.startswith("remove_endpoint"):
            # A failed close leaves the accessory published. The device is no longer in the export
            # list, so the next attach's reconcile withdraws it (a live identity missing from the
            # list is removed), and so does the attach at plugin start.
            self._logger.warning(
                "Matter bridge: %s failed — %s. The accessory may still be in your ecosystems; "
                "it is removed at the next reconnect/attach or when the plugin next starts.",
                what, exc)
        else:
            self._logger.warning("Matter bridge: %s failed — %s", what, exc)

    def _node_reports_failures(self) -> bool:
        """True only when the running node's hello version PROVES it is 0.19.0 or later (it records
        failed operations in ``failedEndpoints``). Unknown is False: nothing is then assumed to be
        named elsewhere."""
        try:
            raw = getattr(getattr(self.client, "hello", None), "bridge_version", None)
            if not isinstance(raw, str):
                return False
            numeric = raw.strip().split("+", 1)[0].split("-", 1)[0]
            return compare_versions(
                numeric, bridge_protocol.FAILED_ENDPOINTS_MIN_NODE_VERSION) in ("current", "newer")
        except Exception:  # pylint: disable=broad-except
            return False

    def _upsert_failure_tail(self, what: str, exc: BaseException) -> str:
        """What is true after a failed ``upsert_endpoint`` (not the #355 case, which has its own line).

        * The device already has an endpoint (a rename or spec change): the accessory stays as it
          was. A failed update is never retried by the plugin; the next attach's reconcile
          updates every live accessory from the full list, so the change lands then.
        * No endpoint, on a node that records failures (0.19.0+), for an ``internal`` error or one
          with no answer: the node may have recorded it, in which case the next status poll names
          it and the plugin retries the create (:data:`EXPORT_RETRY_INTERVAL` on a device change,
          :data:`EXPORT_BACKGROUND_RETRY_INTERVAL` otherwise).
        * Anything else (an older or unknown node records nothing, and a refusal other than
          ``internal`` is made before anything is recorded): nothing retries before a reconnect.
        """
        found = re.search(r"\bdev (\d+)", what)
        with self._failure_lock:
            has_endpoint = bool(found) and int(found.group(1)) in self._endpoint_device_ids
        if has_endpoint:
            return ("The accessory stays as it was in your ecosystems; the change is applied at the "
                    "next reconnect/attach.")
        code = getattr(exc, "code", None) if isinstance(exc, bridge_protocol.BridgeProtocolError) else None
        if self._node_reports_failures() and code in (None, bridge_protocol.ERR_INTERNAL):
            return ("The device is not exported. If the bridge node reports it as failed, the plugin "
                    "names it in a following line and retries the create when the device changes "
                    "(at most every %d seconds) and every %d minutes otherwise." % (
                        int(EXPORT_RETRY_INTERVAL), int(EXPORT_BACKGROUND_RETRY_INTERVAL // 60)))
        return "The device is not exported until the next reconnect/attach."


def reachable_of(dev: Any) -> bool:
    """§4.1 ``reachable`` for an Indigo device (XAC8).

    ``enabled`` is the user's comm-enabled flag and ``configured`` is Indigo's
    "this device's config dialog has been run" flag; a device failing either is
    one an ecosystem should grey out rather than time out against. Both are
    real base-class properties, and both default to *unreachable* when absent —
    a device we cannot read is not a device we should claim is fine.
    """
    return bool(getattr(dev, "enabled", False)) and bool(getattr(dev, "configured", False))


def _command_executor():
    """The default command worker — see :meth:`ExportBridge._command_worker`."""
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="matter-export-cmd")


class DeviceLookupFailed(Exception):
    """Indigo could not answer a device lookup (as opposed to "no such device")."""


def _indigo_device_strict(device_id: int) -> Any:
    """``indigo.devices[device_id]``; ``None`` only when it is genuinely absent; RAISES
    :class:`DeviceLookupFailed` when Indigo failed to answer. The strict twin of
    :func:`_indigo_device`. Used by `ExportBridge._spec_for`, which turns "absent" into a deletion,
    and by `ExportBridge._apply_command`, which must tell "gone" from "the lookup failed"."""
    import indigo  # pylint: disable=import-outside-toplevel

    try:
        return indigo.devices[int(device_id)]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    except Exception as exc:  # pylint: disable=broad-except
        raise DeviceLookupFailed(str(exc)) from exc


def _indigo_device(device_id: int, logger: Any = None) -> Any:
    """``indigo.devices[device_id]`` or ``None``. Imported lazily, see below.

    The narrow catch is the point. "This id is not in the device table" is the
    expected answer for an allow-list entry whose device was deleted, and the
    caller handles it — but the bare ``except Exception`` that used to be here
    gave the same silent ``None`` to a broken IPC connection, a permissions
    failure, or any other reason IndigoServer could not answer. Those look
    identical from the outside ("device %s no longer exists") and lead the user
    to delete an export that was never the problem.
    """
    # The import is deferred so this module stays importable (and unit-testable)
    # without the Indigo runtime, the same posture export_catalog/export_store
    # take. Every real call site is inside the running plugin.
    import indigo  # pylint: disable=import-outside-toplevel

    try:
        return indigo.devices[int(device_id)]
    except (KeyError, IndexError, TypeError, ValueError):
        # Genuinely absent (or an id that is not one). The caller's message —
        # "the Indigo device no longer exists" — is true.
        return None
    except Exception as exc:  # pylint: disable=broad-except
        if logger is not None:
            logger.warning(
                "Matter bridge: could not read Indigo device %s (%s: %s). This is NOT the device "
                "having been deleted — it is Indigo failing to answer.",
                device_id, type(exc).__name__, exc)
        return None
