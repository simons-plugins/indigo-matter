"""indigo-matter — Matter device support for the Indigo home automation server.

Lifecycle glue and the device/action bridge. All I/O lives on the asyncio loop
owned by :class:`AsyncRuntime`; this class wires the async services in
``startup``, runs a non-I/O watchdog in ``runConcurrentThread``, tears
everything down in ``shutdown``, and bridges Indigo device actions onto the
loop. Everything Indigo reaches only through XML-named callbacks — the IWS
HTTP handlers, the export dialog, pairing/fabric management, and the
matter-server/bridge-node menus — has moved to mixins (issue #146), except
the Set Sensitivity Level custom action (``actionSetSensitivityLevel`` and
its ``getSensitivityLevels`` picker), which stays with the action bridge:
:class:`HttpApiMixin`, :class:`ExportDialogMixin`, :class:`PairingMenuMixin`,
:class:`MatterServerMenuMixin`, :class:`ExportRecoveryMenuMixin`,
:class:`BridgeAgentMenuMixin`, :class:`DiagnosticsMenuMixin` — the last three
split from one former ``server_menu_mixin.py`` (issue #146: mixins are
required so callbacks resolve as flat attributes; nothing requires them to
share a file).
``plugin_constants.py`` holds the shared constants and prefs helpers;
``pairing_page.py`` holds the pairing IWS page template. ``Plugin`` composes all
seven mixins so every callback still resolves as a plain attribute on the
``Plugin`` class, which is how Indigo looks them up.

See ``docs/PRD-indigo-matter-plugin.md``, ``docs/IMPLEMENTATION.md`` (protocol +
scaffold) and ``docs/API.md`` (the Domio contract). matter-server protocol field
names are isolated in ``protocol.py``.
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
from typing import Optional

import indigo  # provided by the Indigo runtime

from async_runtime import AsyncRuntime
from bridge_agent_menu_mixin import BridgeAgentMenuMixin
from commission_jobs import CommissionJobs
import ct_bounds
from ct_calibration import CTCalibrationEngine
import device_settings
from device_names import device_log_name as _device_log_name
from device_sync import (NODE_ENERGY_KEYS, NO_METER_TEXT, DeviceSync, NoHandlerForDevice,
                         NodeDeviceTombstones)
from diagnostics_menu_mixin import DiagnosticsMenuMixin, MatterUnavailable
import bridge_health
import export_bridge
from export_bridge import ExportBridge
import export_dialog_mixin      # noqa: F401 (tests patch EXPORT_PICKER_LIMIT)  # pylint: disable=unused-import
from export_dialog_mixin import ExportDialogMixin
from export_recovery_menu_mixin import ExportRecoveryMenuMixin
from export_store import ExportStore
from http_api_mixin import HttpApiMixin
from http_handlers import HttpApi
from launch_agent import (RESPAWN_LOOP_PHRASE, RESPAWN_UNDECIDED, STARTUP_GRACE_SECONDS, VERDICT_CONFLICT_FREE,
                          VERDICT_DEAD, VERDICT_RESPAWNING)
from matter_client import MatterClient
from matter_handlers.base import NothingSentLogged
from matter_handlers.door_lock import PIN_FAILURE_NOTE
from matter_handlers.registry import HandlerRegistry
from node_replace_menu_mixin import NodeReplaceMenuMixin
from matter_handlers.settings import implements, settings_for_type
import matter_server_menu_mixin  # noqa: F401 (tests patch ServerProcess)  # pylint: disable=unused-import
from matter_server_menu_mixin import MatterServerMenuMixin
from pairing_menu_mixin import PairingMenuMixin
import protocol
from protocol import MatterWrite, Protocol
from server_process import BACKUP_MENU, INSTALL_MENU, ServerProcess, version_drift
from ws_json_client import MIN_HEALTHY_UPTIME

from plugin_constants import (
    COMMAND_TIMEOUT, MAX_RESUBSCRIBE_ATTEMPTS, NODE_TOMBSTONES_PREF, ON_TIME_RETIRED_PREF,
    PLUGIN_NAME, PORT_CONFLICT_CHECK_INTERVAL, REMOVED_STATE_LOG_PREF, RESUBSCRIBE_TICKS, RETIRED_NODES_PREF,
    SURVEY_LOG_PREF, host_problem, removed_from_host, sanitize_host, server_location,
)
import settings_report

# Re-exported for the test suite, which reaches into this module's namespace
# (tests/test_*.py do `plugin_mod.<name>`) and for backwards compatibility with
# anything importing these from `plugin`. See issue #146.
# pylint: disable=unused-import
import bridge_agent            # noqa: F401  (tests patch bridge_agent.BridgeProcess)
import export_catalog          # noqa: F401
import export_handlers         # noqa: F401
from pairing_page import _escape, _pairing_html   # noqa: F401
from plugin_constants import (  # noqa: F401
    ALL_OPTION_ID, DECOMMISSION_TIMEOUT, EXCLUDED_OPTION_PREFIX, EXPORT_PICKER_LIMIT,
    FACTORY_RESET_TIMEOUT, LIST_ERROR_OPTION, MENU_MANAGE_EXPORTS,
    MENU_UNPAIR_ECOSYSTEM, NO_MATCH_OPTION, NO_SELECTION_ID, NO_SELECTION_LABEL,
    PAIRING_READ_TIMEOUT, ROW_ERROR_LABEL, SURVEY_READ_TIMEOUT,
    TRUNCATED_OPTION, UNPAIR_TIMEOUT, WINDOW_OPEN_TIMEOUT,
)

#: The sensitivity setting's declaration, resolved once from the registry.
#: Shared by BOTH entry points that can change it — the Edit Device dialog and
#: issue #85's "Set Sensitivity Level" action — so the two cannot drift on the
#: cluster, the attribute, or what counts as a successful write.
_SENSITIVITY_SETTING = next(
    s for s in settings_for_type("matterMotionSensor") if s.key == "sensitivityLevel")


def _dead_verdict_cause_text(agent) -> str:
    """Describe WHY a VERDICT_DEAD agent didn't survive its own bootstrap.

    Extracted out of :meth:`Plugin._check_agent_port_conflict` (pylint
    too-many-branches) as well as because the wording rule stands on its own: don't
    guess EADDRINUSE — that used to be hard-coded even when the err log said
    something else (or nothing) entirely. Classify the actual FATAL line instead
    (``LaunchAgent.describe_fatal_cause``); only an EADDRINUSE hit gets the
    bind-race wording.
    """
    cause = agent.describe_fatal_cause()
    if cause is None:
        return "the cause is unknown"
    if cause.kind == "port-conflict":
        return (f"most likely it lost the port {agent.spec.port} bind race and "
                f"exited on EADDRINUSE ({cause.message})")
    # cause.message may itself already end with a sentence (the storage-lock kind
    # always does — its remedy sentence). The caller's own template always appends
    # ". See <path>." after this text, so a trailing period here would double up.
    return cause.message.rstrip(".")



def _resolved_text(agent, previous: str) -> Optional[str]:
    """The line announcing that a report from :meth:`Plugin._check_agent_port_conflict`
    has cleared, "" to clear it silently, or None to keep it standing.

    A start-up loop (issue #374) is resolved only when our managed pid is the one
    listening on the port — authoritative; a fresh attempt that has a pid but has not
    bound yet is not "running again". A #182 port conflict keeps its old gate: a pid.
    """
    if RESPAWN_LOOP_PHRASE in previous:
        if not agent.managed_pid_holds_port():
            return None
        return f"{agent.spec.package} is running again; the start-up problem reported earlier is resolved."
    if not agent.managed_job_has_pid():
        return ""
    return (f"{agent.spec.package} now owns port {agent.spec.port} again; the port conflict reported "
            f"earlier is resolved.")


def _unreachable_state(dev_id, logger=None):
    """True/False: is this Indigo device flagged "unreachable"? None: could not tell.

    A device that is gone (KeyError) is not unreachable; any OTHER failure to ask is
    logged and answered None, so the caller can say "could not tell" rather than guess.
    """
    try:
        return getattr(indigo.devices[dev_id], "errorState", "") == "unreachable"
    except KeyError:
        return False
    except Exception as exc:  # pylint: disable=broad-except
        if logger is not None:
            logger.warning("%s: could not tell whether the device is reachable (%s); "
                           "its settings may be out of date", _device_log_name(dev_id), exc)
        return None


def _is_flagged_unreachable(dev_id, logger=None) -> bool:
    """For the stale NOTE: "could not tell" counts as possibly out of date."""
    return _unreachable_state(dev_id, logger) is not False


def _submit_setting_write(plugin, node_id, endpoint_id, dev_id, plan) -> None:
    """Submit ``_apply_setting`` to the loop and LOG anything that escapes it.

    ``runtime.submit`` returns a future nobody awaits, so an exception raised outside
    every guard in the coroutine would otherwise vanish without a trace.
    """
    future = plugin.runtime.submit(plugin._apply_setting(node_id, endpoint_id, dev_id, plan))
    add = getattr(future, "add_done_callback", None)
    if add is None:
        return

    def log_escape(done) -> None:
        if done.cancelled():
            plugin.logger.warning(
                '%s: "%s" was interrupted because the plugin was stopping; check the device\'s value',
                _device_log_name(dev_id), plan.setting.label)
            return
        exc = done.exception()
        if exc is not None:
            plugin.logger.error('%s: "%s" failed unexpectedly: %s',
                                _device_log_name(dev_id), plan.setting.label, exc)

    add(log_escape)


def _shown_setting_value(dev_id, key):
    """What Indigo's state ``key`` holds now, or a sentinel that equals nothing.

    Lets ``_apply_setting`` tell "the state write never happened" from "it happened
    and a later step failed". Any failure to look reads as "not shown": the
    conservative answer is to mark the setting unread.
    """
    try:
        return indigo.devices[dev_id].states[key]
    except Exception:  # pylint: disable=broad-except
        # Absorbing: an unreadable state is treated as not written (marks unread).
        return object()


def _record_setting_outcome(plugin, dev_id, plan, cause) -> None:
    """Record (cause given) or clear (None) the setting's failure text; never raises."""
    try:
        if cause is None:
            plugin.device_sync.clear_setting_failure(dev_id, plan.setting)
        else:
            plugin.device_sync.record_setting_failure(dev_id, plan.setting, plan.value, cause)
    except Exception as exc:  # pylint: disable=broad-except
        # the ERROR line already said what failed; this says the state did not follow
        plugin.logger.warning("%s: could not update the settings error (%s)",
                              _device_log_name(dev_id), exc)


#: kThermostatAction members that ask the thermostat for values rather than change it.
_THERMOSTAT_REQUEST_ACTIONS = ("RequestStatusAll", "RequestMode", "RequestEquipmentState",
                               "RequestTemperatures", "RequestHumidities", "RequestDeadbands",
                               "RequestSetpoints")


def _indigo_action_name(action, *attrs: str) -> str:
    """The action in the words Indigo uses (``TurnOn``, ``SetFanMode``), for a log line. Never raises.

    Reads the first of ``action.<attrs>`` that is set and takes the enum's ``name``, falling
    back to its ``str``; ``"that action"`` when none is set. Measured on Indigo 2026.1: an
    action enum's ``.name`` and ``str()`` both give the bare name (``TurnOn``)."""
    try:
        value = next((v for v in (getattr(action, a, None) for a in attrs) if v is not None), None)
        if value is None:
            return "that action"
        name = getattr(value, "name", None)
        return name if isinstance(name, str) and name else str(value)
    except Exception:  # pylint: disable=broad-except
        # Absorbing: this only decorates a log line that must still be written.
        return "that action"


def _build_and_send(plugin, dev, action, *attrs: str) -> None:
    """Build an Indigo device action's Matter command(s) and send them (issue #401).

    Every way this can end without a command is said out loud, naming the device and the action:

    * the device has no node/endpoint props yet (not set up against a Matter node): an ERROR
      line, checked BEFORE building so no handler is asked to read props that are not there;
    * no handler exists for the device type: an ERROR (a plugin fault, true of every action);
    * the handler has no command for this action (``None``/``[]``): a WARNING;
    * the handler already logged why it sent nothing (``NothingSentLogged``): no second line;
    * building raised: an ERROR with the traceback, and the device is marked "cmd failed" like
      any other failed command.

    The first, third and fourth are skips and leave the device's error state alone. Only
    BUILDING is guarded; sending keeps its own handling.
    """
    name = _indigo_action_name(action, *attrs)
    props = dev.pluginProps
    if props.get("nodeId") in (None, "") or props.get("endpointId") in (None, ""):
        plugin.logger.error('"%s": %s was not sent: the device has not been set up against a Matter '
                            "node yet", dev.name, name)
        return
    try:
        commands = plugin.device_sync.build_command(dev, action)
    except NoHandlerForDevice as exc:
        plugin.logger.error('"%s": the Matter plugin has no handler for device type %s; nothing was sent',
                            dev.name, exc.type_id)
        return
    except Exception as exc:  # pylint: disable=broad-except
        # Absorbing: anything a handler raises while building (a value that is not a number).
        # Safe because it is reported at ERROR naming the device and the action, with the
        # traceback, and the device is marked; it only keeps Indigo from printing a bare traceback.
        plugin.logger.error('"%s": could not build the Matter command for %s: %s',
                            dev.name, name, exc, exc_info=True)
        try:
            dev.setErrorStateOnServer("cmd failed")
        except Exception as flag_exc:  # pylint: disable=broad-except
            # Absorbing: the error line above already told the user; flagging is a bonus.
            plugin.logger.warning('"%s": could not mark the device after that failure: %s', dev.name, flag_exc)
        return
    if isinstance(commands, NothingSentLogged):
        return  # the handler already said why; one line per press
    if commands is None or (isinstance(commands, list) and not commands):
        plugin.logger.warning('"%s": the Matter plugin has no command for %s on this device; nothing was sent',
                              dev.name, name)
        return
    plugin._send_built_commands(commands, dev)  # pylint: disable=protected-access


def _prune_unoffered_failures(plugin, dev_id, typeId, props) -> None:
    """Drop failure sentences for settings the device positively no longer implements
    (``implements`` False; unknown is not False). Nothing could ever clear them."""
    try:
        lists = plugin._setting_attribute_list_lookup(props)
        for setting in settings_for_type(typeId):
            if implements(lists(setting.cluster), setting.attribute) is False:
                plugin.device_sync.clear_setting_failure(dev_id, setting)
    except Exception:  # pylint: disable=broad-except
        # housekeeping before opening a dialog: never blocks it
        plugin.logger.warning("%s: could not prune old setting failures", _device_log_name(dev_id),
                              exc_info=True)


def _matter_connected(plugin) -> bool:
    """Is the plugin connected to matter-server? No permissive default: a client with
    no ``connected`` attribute is NOT connected."""
    client = getattr(plugin, "matter", None)
    return client is not None and bool(getattr(client, "connected", False))


def _matches_superseded(plan, values, superseded) -> bool:
    """Is this planned write's field equal to an older dialog's seed?"""
    return any(device_settings.matches_seed(plan.setting, values, old) for old in superseded)


def _drop_superseded(plugin, dev_id, values, plans, superseded) -> list:
    """Drop a planned write that is just an OLDER dialog's untouched seed.

    When a stale-looking dialog record is replaced, the old dialog may still be open.
    Saved untouched, its fields differ from the new slot's seeds (the device moved on)
    and would count as edits. A field equal to a superseded seed is not a choice the
    user made, so it is not written; the log says so.
    """
    kept = []
    for plan in plans:
        if _matches_superseded(plan, values, superseded):
            plugin.logger.warning(
                "%s: %s was not written: the value matches what an older settings window for "
                "this device started with; reopen the settings and set it again",
                _device_log_name(dev_id), plan.setting.label)
        else:
            kept.append(plan)
    return kept


def _connected_and_reconciled(plugin, dev_id) -> bool:
    """Connected to matter-server AND this device's node read this run."""
    if not _matter_connected(plugin):
        return False
    try:
        node_id = indigo.devices[dev_id].pluginProps.get("nodeId")
        return bool(plugin.device_sync.node_reconciled(int(node_id)))
    except Exception:  # pylint: disable=broad-except
        # cannot tell: treat as not yet reconciled (the harmless wording)
        plugin.logger.debug("could not tell whether device %s's node was reconciled",
                            dev_id, exc_info=True)
        return False


#: A remembered dialog seed older than this, found when another dialog opens on the same
#: device, is treated as abandoned (the client crashed or dropped before closedDeviceConfigUi
#: fired) and replaced. Judged ONLY at open: one dialog left open for an hour still saves.
SEED_SLOT_MAX_AGE = 600.0

#: How many replaced dialogs' seeds are remembered as superseded on a slot.
SEED_SUPERSEDED_MAX = 3


def _remember_seed(plugin, dev_id, seeds: dict) -> None:
    """Remember what a dialog was seeded with, per device.

    A SECOND open before the first closes makes the slot ambiguous - nobody can say
    which dialog a Save is from, so neither may use the seed - unless the first is older
    than ``SEED_SLOT_MAX_AGE``, which is taken as abandoned and replaced.
    """
    clock = getattr(plugin, "_seed_clock", time.monotonic)
    now = clock()
    slots = vars(plugin).setdefault("_dialog_seeds", {})
    existing = slots.get(dev_id)
    if existing is not None and now - existing["stamp"] <= SEED_SLOT_MAX_AGE:
        existing["ambiguous"] = True
        return
    superseded: list = []
    if existing is not None:
        plugin.logger.info(
            "%s: an unclosed settings dialog record from %.0f minutes ago was discarded",
            _device_log_name(dev_id), (now - existing["stamp"]) / 60)
        # The old dialog may still be open and may still be saved. Its seeds are kept
        # (bounded) as SUPERSEDED: a field still equal to one of them is that old dialog
        # untouched, and must not be written as if the user had chosen it.
        superseded = [existing["seeds"], *existing.get("superseded", [])][:SEED_SUPERSEDED_MAX]
    slots[dev_id] = {"seeds": seeds, "ambiguous": False, "stamp": now, "superseded": superseded}


def _usable_seeds(plugin, dev_id):
    slot = vars(plugin).get("_dialog_seeds", {}).get(dev_id)
    return None if slot is None or slot["ambiguous"] else slot["seeds"]


class Plugin(HttpApiMixin, ExportDialogMixin, PairingMenuMixin, MatterServerMenuMixin,
             ExportRecoveryMenuMixin, BridgeAgentMenuMixin,
             DiagnosticsMenuMixin, NodeReplaceMenuMixin, indigo.PluginBase):
    """Matter plugin entry point."""

    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs, **kwargs):
        super().__init__(plugin_id, plugin_display_name, plugin_version, plugin_prefs, **kwargs)
        self.debug = bool(plugin_prefs.get("verboseLogging", False))
        self._version = plugin_version
        self._start_ts = time.monotonic()

        self.runtime: AsyncRuntime | None = None
        self.proto = Protocol()
        self.registry = HandlerRegistry()
        self.device_sync = DeviceSync(self.registry, self.logger)
        self.matter: MatterClient | None = None
        self.jobs: CommissionJobs | None = None
        self.http: HttpApi | None = None
        self.server_process: ServerProcess | None = None
        # Periodic port-conflict check (#182): when it may next run, and the last
        # verdict logged so a standing conflict is reported once, not every pass.
        self._next_port_check: float = 0.0
        self._last_port_conflict: str | None = None
        # (running, pinned) pairs the matter-server version check has already reported (#75),
        # so reconnect churn doesn't repeat a line; a different running version is heard again.
        self._drift_reported: set[tuple[str, str]] = set()
        # Fabric label (#397): (desired, applied) pairs for which matter-server answered a set
        # with success but kept another label. Such a pair is neither re-sent nor re-warned on
        # later connects; a changed preference makes a new pair, so both re-arm. And whether the
        # one unverifiable set per run (label read answered in an unusable shape) has succeeded.
        self._fabric_label_unapplied_reported: set[tuple[str, str]] = set()
        self._fabric_label_blind_set_done = False
        # Same, for the bridge agent (#187) — a SEPARATE pair of state variables
        # because the two agents start/stop on unrelated triggers (serverLocation
        # vs the export allow-list) and must not silence each other's verdicts.
        self._next_bridge_port_check: float = 0.0
        self._last_bridge_port_conflict: str | None = None
        # The EXPORT bridge node's LaunchAgent (E7). Built lazily and only ever
        # by a path that means to run it: a fresh install must be inert (XAC1),
        # and constructing this in startup would be one `ensure_installed` away
        # from a plist for a bridge nobody has asked for.
        self.bridge_process = None
        # The export allow-list (PRD §5.1). Built in startup, before anything
        # can consult it; None means "the plugin has not started yet", which
        # every export callback checks rather than assuming.
        self.exports: ExportStore | None = None
        # The outbound export engine (PRD-indigo-matter-export §5.4). Built in
        # startup; it owns the bridge client and starts one only when something
        # is actually exported (XG5).
        self.export_bridge: ExportBridge | None = None
        # Issue #293's calibration action — built in startup, once
        # export_bridge (and its ct_learner) exists; the action callback
        # checks for None the same way every export callback checks
        # export_bridge itself.
        self._ct_calibration: CTCalibrationEngine | None = None
        #: The allow-listed device ids, cached as a plain frozenset attribute.
        #: ``deviceUpdated`` fires for EVERY device on the server, so its guard
        #: has to be one attribute load and one hash lookup — no lock, no
        #: rebuild, no allocation. Refreshed only by :meth:`_exports_changed`.
        self._exported_ids: frozenset[int] = frozenset()
        #: Whether ``indigo.devices.subscribeToChanges()`` has been issued.
        self._subscribed_to_devices = False
        #: Whether a ``deviceUpdated`` has arrived since the subscription was
        #: issued — the only observable evidence that it actually took.
        self._device_updates_seen = False
        #: How many watchdog ticks have passed with a subscription and no
        #: ``deviceUpdated``, and how many times we have re-issued it.
        self._no_update_ticks = 0
        # Latch: the watchdog has already said the matter-server client is halted.
        self._matter_halted_reported = False
        self._resubscribe_attempts = 0
        #: Set once the watchdog has said out loud that it is giving up, so the
        #: one line naming the consequence is said once and not every 15s.
        self._resubscribe_gave_up = False
        #: Device ids whose export callback is currently failing. This callback
        #: fires on every change of an exported device, so a stuck failure would
        #: otherwise write one traceback per dimmer-ramp step; cleared on the
        #: first success so a second, later outage is still heard.
        self._export_callback_failed: set[int] = set()
        self._install_thread: threading.Thread | None = None
        self._stopping = False
        # When WE restart matter-server (menu / post-install), the client sees a brief
        # outage — suppress the "appears to be crashing" diagnostic until this deadline
        # (cleared early on a successful reconnect). _restart_notice_shown dedups the
        # "restarting…" info line to once per window.
        self._restart_expected_until = 0.0
        self._restart_notice_shown = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def _server_prefs(self) -> dict:
        """Current prefs with local-mode pinning applied — build every ServerProcess here.

        Local mode is turnkey: the plugin runs matter-server on loopback and dials it
        there, so a stale or blank host/port can never be used. That pinning lands in a
        COPY (only ``serverLocation``/``manageLaunchAgent`` are persisted), so anything
        constructing a ServerProcess from raw ``pluginPrefs`` skips it and can write a
        different plist than startup does — which, because ``_apply_plist`` reloads on a
        digest change, would flip-flop the server on every reload. One helper keeps every
        call site honest.
        """
        prefs = dict(self.pluginPrefs)
        location = server_location(prefs)
        if location == "local":
            prefs["matterServerHost"] = "localhost"
            prefs["matterServerPort"] = "5580"
            prefs["matterServerPath"] = "/ws"
            prefs["matterServerListenAddress"] = "127.0.0.1"
        prefs["serverLocation"] = location
        return prefs

    def startup(self) -> None:
        self.debug = bool(self.pluginPrefs.get("verboseLogging", False))
        # One user-facing choice — is matter-server on this Mac? — drives both
        # the connection target and whether the plugin runs the server.
        prefs = self._server_prefs()
        location = prefs["serverLocation"]
        managed = location == "local"
        # Persist the resolved choice so the config UI and later reads agree
        # (also migrates pre-2026.6 prefs that had no serverLocation key).
        self.pluginPrefs["serverLocation"] = location
        self.pluginPrefs["manageLaunchAgent"] = managed

        # Load the export allow-list first: it is pure prefs I/O, and E3's
        # bridge wiring will need it already populated when it starts. An
        # unreadable list must not stop the (inbound) plugin starting, so
        # ExportStore degrades to empty and preserves the blob rather than
        # raising — see export_store._corrupt.
        # prefs are read through a getter, not captured: Indigo can rebind
        # self.pluginPrefs when the user saves the PluginConfig dialog, and a
        # store holding the old mapping would write to an orphan. savePluginPrefs
        # is the flush the store commits through before it trusts a write.
        self.exports = ExportStore(
            lambda: self.pluginPrefs, self.logger,
            save_prefs=self._save_plugin_prefs,
            entry_validator=self._reject_unexportable_entry,
        )
        if len(self.exports):
            self.logger.info("Matter export allow-list: %d device(s) exported", len(self.exports))
        self._reconcile_exports()

        # Which devices have already had their settable-attribute report logged
        # (issue #191). Same prefs discipline as the export store: read through a
        # getter and commit via savePluginPrefs, because Indigo rebinds
        # self.pluginPrefs when the PluginConfig dialog is saved and a captured
        # mapping would be written to an orphan.
        self.survey_log = settings_report.SurveyLog(save=self._save_survey_log)
        self.survey_log.load(self.pluginPrefs.get(SURVEY_LOG_PREF, ""))
        self.device_sync.survey_log = self.survey_log

        # Node-device tombstones (issue #204, ADR-0008). Same prefs discipline
        # as survey_log above — read through a getter, committed via
        # savePluginPrefs, because self.pluginPrefs is rebound when the
        # PluginConfig dialog is saved.
        self.node_tombstones = NodeDeviceTombstones(save=self._save_node_tombstones, logger=self.logger)
        self.node_tombstones.load(self.pluginPrefs.get(NODE_TOMBSTONES_PREF, ""))
        self.device_sync.node_tombstones = self.node_tombstones

        # Nodes retired by "Replace a Matter node…" (issue #364). Same class and
        # prefs discipline as the tombstones above, under its own key.
        self.retired_nodes = NodeDeviceTombstones(save=self._save_retired_nodes, logger=self.logger)
        self.retired_nodes.load(self.pluginPrefs.get(RETIRED_NODES_PREF, ""))
        self.device_sync.retired_nodes = self.retired_nodes

        # getDeviceStateList's "last reported removed-set" per device (issue
        # #312) — same prefs discipline as survey_log above.
        self.removed_state_log = device_settings.RemovedStateLog(save=self._save_removed_state_log)
        self.removed_state_log.load(self.pluginPrefs.get(REMOVED_STATE_LOG_PREF, ""))

        self._announce_retired_on_time_state()

        self.runtime = AsyncRuntime(self.logger)
        self.runtime.start()

        if managed:
            try:
                self.server_process = ServerProcess(prefs, self.logger)
                self.server_process.ensure_installed()
            except Exception as exc:  # pylint: disable=broad-except
                # Absorbing: anything ServerProcess's constructor or ensure_installed()
                # raises. Safe because the matter-server agent is optional and gated off by
                # default: startup continues to build the MatterClient either way, and the
                # `self.server_process` guard on the next line is written for exactly this
                # post-failure state. NOTE (#310): this does collapse two outcomes — a
                # ctor failure leaves server_process None, while an ensure_installed()
                # failure leaves it SET but possibly not installed. Nothing distinguishes
                # them today; the traceback is the only evidence.
                self.logger.exception(exc)

        # Only in managed/local mode can we read the server's own error log; in remote
        # mode there is no local log to surface.
        on_repeated_failure = self._on_server_unreachable if self.server_process else None
        self.matter = MatterClient(
            self.proto, self.logger, prefs,
            on_event=self._on_matter_event,
            on_connect=self._resync,
            on_disconnect=self._on_disconnected,
            on_repeated_failure=on_repeated_failure,
            on_late_response=self._on_late_matter_response,
            # #340: the client's per-attempt "connection lost" warnings are the
            # bulk of a restart's log noise, and they are emitted where nothing
            # knows the outage was ordered. Hand it the same window the
            # diagnostic below reads, rather than a second copy of the state.
            outage_expected=self._restart_expected,
        )
        self.jobs = self._build_commission_jobs()
        self.http = HttpApi(
            self.jobs, self.logger,
            status_provider=self._status_body,
            decommission_provider=self._decommission_sync,
            diagnostics_provider=self._diagnostics_sync,
        )

        # Export (outbound) — built unconditionally, started only if the
        # allow-list is non-empty. Both decisions live in _exports_changed.
        self.export_bridge = ExportBridge(
            self.exports, self.runtime, self.logger, lambda: self.pluginPrefs,
            plugin_version=self._version, plugin_id=self._export_plugin_id(),
            # The un-export debt (XAC7) is written to prefs and has to reach
            # disk to be worth writing: the failure it covers is the plugin
            # never getting another chance to say it.
            save_prefs=self._save_plugin_prefs,
            # E7's LaunchAgent seams. Passed unconditionally — the bridge is
            # gated by the ALLOW-LIST, not by startup, so handing them over here
            # installs nothing (XAC1). ExportBridge calls them on the
            # empty↔non-empty transitions and nowhere else.
            agent_start=self._start_bridge_agent,
            agent_stop=self._stop_bridge_agent,
            agent_diagnose=self._bridge_agent_diagnosis,
        )
        self._ct_calibration = CTCalibrationEngine(
            self.exports, self._indigo_device, self.export_bridge.ct_learner, self.logger)
        self._exports_changed()

        run_future = self.runtime.submit(self.matter.run())
        # if the run-loop coroutine ever dies, surface it rather than parking the
        # exception on an unretrieved future.
        run_future.add_done_callback(self._log_run_future)
        # reconcile is driven by on_connect (_resync), so it runs on first connect
        # and again on every reconnect — no separate initial-sync task needed.
        self.logger.info("%s started", PLUGIN_NAME)

    def _log_run_future(self, fut) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            self.logger.exception(exc)

    def _announce_retired_on_time_state(self) -> None:
        """Say once that the ``onTime`` device SETTING is gone (#197).

        Only the setting is retired. The ``onTime`` *state* is not withdrawn —
        workspace ADR-0007 keeps it, flagged, precisely because a live
        experiment (ADR-0006's Confirmation, 2026-08-11) found that withdrawing
        a state leaves any trigger already bound to it silently orphaned:
        still enabled, nothing in the log, its own dialog quietly repointed at
        a different, real state. Kept instead, a trigger built on the
        ``onTime`` state stays bound to what its author actually built — it
        simply never fires, because ``deviceStartComm``/``_prime_retired_on_time_state``
        pin the state at 0 with ``uiValue="<unused>"`` on every start and
        nothing else writes it. So this notice no longer has a broken binding
        to warn about; it only has to say the setting is gone from the dialog
        and where the state stands now.

        Counted per DEVICE THAT ACTUALLY HAD THE STATE, not per relay. Only relays
        implementing OnOff's Lighting feature ever carried it — ``getDeviceStateList``
        withdrew it from the rest (#190), and on the dev fabric that is two plugs in
        four. Telling the other two that a setting of theirs was retired sends
        them looking for something they never had.

        ``dev.states`` is the right evidence and this is the right MOMENT to read
        it: Indigo calls ``startup`` before ``deviceStartComm``, and it is
        ``deviceStartComm`` that forces ``stateListOrDisplayStateIdChanged`` and
        so migrates the device to the new state list. So the states read here still
        describe the pre-upgrade world, which is exactly the question being asked.

        The flag is written even when nothing is logged, so a user with no affected
        devices is not re-scanned on every startup for the rest of time.

        Never raises. A cosmetic notice must not be able to stop startup. A failure
        deliberately leaves the flag UNSET so the notice retries next launch —
        losing it entirely is the worse direction.
        """
        try:
            if self.pluginPrefs.get(ON_TIME_RETIRED_PREF, False):
                return
            affected = [dev for dev in indigo.devices.iter("self")
                        if dev.deviceTypeId == "matterRelay" and "onTime" in dev.states]
            if affected:
                self.logger.info(
                    "Matter: the 'Auto-off after' device setting has been removed from "
                    "the Edit Device dialog on %d relay device(s) — Matter's OnTime is a "
                    "parameter of a command this plugin does not send, not a stored "
                    "setting, so it never did anything. The device's 'onTime' state — "
                    "shown as 'OnTime (retired)' in the trigger and control page editors "
                    "— stays on the device, so any trigger already built on it stays "
                    "bound, but it will never update again — the device's properties now "
                    "show it as '<unused>'. Use Indigo's own 'Auto-off after X minutes' "
                    "on the device's turn-on action instead. See issue #197.", len(affected))
            self.pluginPrefs[ON_TIME_RETIRED_PREF] = True
            # Through the shared seam rather than a bare savePluginPrefs(): that is
            # the commit, and without it the flag survives only until the plugin
            # stops — so every reload would re-announce (diagnostics_menu_mixin.py
            # records the same trap for the survey log).
            self._save_plugin_prefs()
        except Exception as exc:  # pylint: disable=broad-except
            # a notice must never break startup
            self.logger.exception(exc)

    # ------------------------------------------------------------------
    # Export wiring (PRD-indigo-matter-export §5.4)
    # ------------------------------------------------------------------
    def _exports_changed(self) -> None:
        """THE seam for "the allow-list changed" — call it after every write.

        Refreshes the hot-path id set, subscribes to device changes if this is
        the first export, and lets the bridge start or stop itself (XG5).
        """
        self._exported_ids = self.exports.ids() if self.exports is not None else frozenset()
        if self._exported_ids:
            self._subscribe_to_device_changes()
        if self.export_bridge is not None:
            self.export_bridge.exports_changed()

    def _subscribe_to_device_changes(self) -> None:
        """Ask the server for every device change — once, and only if we need it.

        Three findings settle the shape of this, all from the Indigo docs rather
        than from what was convenient:

        * ``indigo.devices.subscribeToChanges()`` subscribes to **every device
          on the server**, not ours, and the IOM reference is explicit that it
          "causes a significant amount of traffic between IndigoServer and your
          plugin". The default posture of this plugin is an empty allow-list
          (XG5), so subscribing unconditionally would tax every existing user
          who never exports anything — for callbacks that would return on their
          first line every single time.
        * It is a plain request to the server, not a startup-only registration.
          Issuing it from a menu callback the first time a user exports a device
          works exactly as it does from ``startup``, which is what makes the
          conditional subscription safe: the first export in a session turns it
          on, and every later ``deviceUpdated`` arrives.
        * There is **no unsubscribe** in the canonical scripting reference (only
          ``subscribeToChanges``), so this is a one-way door. We therefore never
          try to turn it off when the allow-list empties again; the hot-path
          guard below already makes a stale subscription free, and a
          "clever" unsubscribe against an undocumented API is exactly the sort
          of thing that fails silently on an Indigo upgrade.

        Note there is deliberately **no ``pluginId`` self-loop guard** here (the
        usual companion to this subscription). It would be dead code: our own
        devices are excluded by the catalog's loop guard, so they can never
        reach the allow-list, and the id-set check below already refuses them.
        The dispatch→state→push path does not loop either — the node
        echo-guards its own writes (§6.4) and a push produces no Indigo change.
        """
        if self._subscribed_to_devices:
            return
        self._issue_device_subscription()

    def _issue_device_subscription(self) -> bool:
        """The bare call, without the once-only guard. True if it did not raise."""
        try:
            indigo.devices.subscribeToChanges()
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: any failure of indigo.devices.subscribeToChanges(), an
            # undocumented, unacknowledged, one-way call. Safe because the consequence
            # is named at ERROR and _resubscribe_tick's bounded watchdog is the retry.
            # Pinned by test_a_failed_subscription_is_loud_and_not_fatal.
            self.logger.error("Matter bridge: could not subscribe to Indigo device changes — "
                              "exported accessories will not follow Indigo state. %s", exc)
            self.logger.exception(exc)
            return False
        self._subscribed_to_devices = True
        self.logger.debug("subscribed to Indigo device changes (export is active)")
        return True

    def _resubscribe_tick(self) -> None:
        """Re-issue ``subscribeToChanges`` if it looks like it never took.

        **Why this exists.** The whole outbound push path rests on one
        undocumented assumption: that ``subscribeToChanges`` works the same
        issued from a menu callback as from ``startup``. The canonical reference
        describes it as a request to the server, which is why it is safe to make
        conditional (see :meth:`_subscribe_to_device_changes`) — but it does not
        *say* so, there is no acknowledgement to check, and no unsubscribe to
        compare against. If the assumption is ever wrong on some Indigo build,
        the symptom is silence: exported accessories simply stop following
        Indigo, with no error anywhere.

        **Giving up is itself news.** Exhausting the attempts used to be a bare
        ``return``, at no log level at all — so the one feature whose entire
        purpose is to break a silence ended by going silent, in exactly the
        house where it had failed to help. It now says so once, naming the
        consequence and the remedy rather than the counter.

        **``_device_updates_seen`` deliberately never re-arms**, and that is a
        known limit rather than an oversight: a subscription that dies *later*
        in a session is not noticed here, because the flag only records that an
        update was seen at some point. Re-arming it on a window would make every
        genuinely quiet house — nobody home, nothing switching for a few minutes
        — re-issue the subscription and eventually warn that export is broken
        when it is working perfectly. The failure this watchdog exists for is a
        subscription that never registered *at all*, which is the one it can
        tell apart from a quiet house, and it stays scoped to that.
        """
        if not self._exported_ids or not self._subscribed_to_devices:
            return
        if self._device_updates_seen:
            return
        if self._resubscribe_attempts >= MAX_RESUBSCRIBE_ATTEMPTS:
            if not self._resubscribe_gave_up:
                self._resubscribe_gave_up = True
                self.logger.warning(
                    "Matter bridge: no Indigo device update has arrived since exporting, after "
                    "re-issuing subscribeToChanges %d times. Unless the house is simply idle, "
                    "exported accessories are NOT following Indigo state and nothing further will "
                    "retry on its own — reload the plugin.", MAX_RESUBSCRIBE_ATTEMPTS)
            return
        self._no_update_ticks += 1
        if self._no_update_ticks < RESUBSCRIBE_TICKS:
            return
        self._no_update_ticks = 0
        self._resubscribe_attempts += 1
        # **Bounded, because "no updates" is also what a quiet house looks
        # like.** A device that nobody touches genuinely produces no callback,
        # so this cannot be a permanent retry loop without being permanent
        # noise. A handful of re-issues covers the case it is for — a
        # subscription that never registered — and after that the evidence is
        # indistinguishable from nothing having happened.
        self.logger.debug(
            "Matter bridge: no device updates since subscribing; re-issuing "
            "subscribeToChanges (attempt %d of %d)",
            self._resubscribe_attempts, MAX_RESUBSCRIBE_ATTEMPTS)
        self._issue_device_subscription()

    def deviceUpdated(self, origDev, newDev):  # noqa: N802
        """Push an exported device's change outward.

        This runs for **every device on the server** (see
        :meth:`_subscribe_to_device_changes`), so the second statement is the
        whole performance story: a frozenset membership test on an int, against
        an attribute the plugin already holds. Nothing is classified, nothing is
        locked and nothing is allocated for a device nobody exported.
        """
        super().deviceUpdated(origDev, newDev)
        # Set for ANY device, before the allow-list gate: the flag is evidence
        # that the *subscription* is alive, and the subscription covers every
        # device on the server. Gating it on an exported device would leave the
        # watchdog re-issuing a perfectly good subscription in any house where
        # the exported devices happen to be idle.
        self._device_updates_seen = True
        if newDev.id not in self._exported_ids:
            return
        if self.export_bridge is None:
            return
        try:
            self.export_bridge.device_updated(origDev, newDev)
        except Exception as exc:  # pylint: disable=broad-except
            # never let export break Indigo's callback
            # Named and rate-limited: a bare traceback here says a device broke
            # but not which one, and this callback fires often enough that a
            # stuck device would bury the rest of the event log.
            if newDev.id not in self._export_callback_failed:
                self._export_callback_failed.add(newDev.id)
                self.logger.error(
                    "Matter bridge: the update of %s (id %s) could not be handed to the bridge "
                    "— %s. Its accessory will show stale state until this clears.",
                    getattr(newDev, "name", ""), newDev.id, exc)
                self.logger.exception(exc)
        else:
            self._export_callback_failed.discard(newDev.id)

    def deviceDeleted(self, dev):  # noqa: N802
        """A deleted device leaves the allow-list and the bridge (PRD §5.4),
        and — since issue #204/ADR-0008 — a deleted matterNode device is
        tombstoned so the next reconcile does not silently recreate it."""
        super().deviceDeleted(dev)
        if dev.deviceTypeId == "matterNode":
            # Widened to cover pluginProps.get too (issue #204 review, fix F):
            # the noqa below claims "a deletion must always complete", which
            # only held for note_node_device_deleted itself — a broken
            # pluginProps read used to escape this try entirely.
            try:
                node_id = dev.pluginProps.get("nodeId")
                if node_id not in (None, ""):
                    self.device_sync.note_node_device_deleted(int(node_id), dev.id)
            except Exception as exc:  # pylint: disable=broad-except
                # a deletion must always complete
                self.logger.exception(exc)
        # Every device type can carry a removed_state_log entry (issue #312),
        # not just matterNode — unlike the tombstone above this is unconditional
        # and unrelated to exports, so it runs before the early return below.
        try:
            log = getattr(self, "removed_state_log", None)
            if log is not None:
                log.forget(dev.id)
        except Exception as exc:  # pylint: disable=broad-except
            # a deletion must always complete
            self.logger.exception(exc)
        if dev.id not in self._exported_ids or self.exports is None:
            return
        try:
            self.exports.remove(dev.id)
            self.logger.info("Removed Matter export for %s (id %s) — the Indigo device was deleted",
                             getattr(dev, "name", ""), dev.id)
        except Exception as exc:  # pylint: disable=broad-except
            # The store rolled back, so the entry survives; the endpoint removal
            # below is still right (the device is gone either way) and the
            # startup sweep will report the orphan.
            self.logger.error("Matter bridge: removing the deleted device %s from the export "
                              "list FAILED — %s", dev.id, exc)
            self.logger.exception(exc)
        self._export_callback_failed.discard(dev.id)
        try:
            if self.export_bridge is not None:
                # Issue #274: the device is confirmed gone — destroy the
                # accessory outright.
                self.export_bridge.remove(dev.id)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: anything export_bridge.remove() raises — the socket is the
            # bridge's, not ours, so this is an expected raise path (see the finally
            # below, which exists because of it). Safe because the deletion has already
            # happened in Indigo and the startup sweep reports any surviving export.
            # Pinned by test_a_raising_endpoint_removal_still_refreshes_the_cache.
            self.logger.exception(exc)
        finally:
            # In a finally because the endpoint removal above can raise (the
            # socket is the bridge's, not ours) and the id-set cache has no
            # other way back in sync: leaving a deleted device in it makes
            # deviceUpdated hand a ghost to the bridge on every later change,
            # and deviceDeleted will never fire for it again.
            try:
                self._exports_changed()
            except Exception as exc:  # pylint: disable=broad-except
                # Absorbing: anything _exports_changed() raises. This one is inside the
                # finally, which is why it must not be removed: an exception raised from a
                # finally REPLACES whatever was in flight and would escape into Indigo's
                # deviceDeleted callback, turning a bookkeeping failure into a broken
                # delete. No test drives this arm (#310 audit).
                self.logger.exception(exc)

    def shutdown(self) -> None:
        self.logger.debug("%s shutting down", PLUGIN_NAME)
        # Signal any in-flight background install to skip its post-npm plugin-state
        # mutation, then wait briefly for it so we don't rewrite the LaunchAgent or
        # prefs against a tearing-down plugin.
        self._stopping = True
        if self._install_thread is not None and self._install_thread.is_alive():
            self._install_thread.join(timeout=5)
        if self.runtime is not None and self.runtime.is_running and self.matter is not None:
            try:
                self.runtime.submit(self.matter.close()).result(timeout=4)
            except Exception as exc:  # pylint: disable=broad-except
                # Absorbing: anything closing the matter-server connection raises during
                # shutdown, on a future already capped at 4s. Safe, and deliberately quiet,
                # because the connection is being abandoned anyway and shutdown must reach
                # the bridge-stop below; a failure to close something we are discarding is
                # teardown noise, not news. NOTE (#310): this level was never argued for in
                # a commit or pinned by a test — it is day-one code.
                self.logger.debug("matter close error: %s", exc)
        # Same ordering rule as the controller client: close the socket while the
        # loop still exists to close it on. The bridge *agent* is deliberately
        # left running (PRD §5.4 / PM-B) — a plugin reload must not un-pair
        # anyone's ecosystems.
        if self.runtime is not None and self.runtime.is_running and self.export_bridge is not None:
            self.export_bridge.stop()
        self.export_bridge = None
        if self.runtime is not None:
            self.runtime.stop()
            self.runtime = None

    async def _read_fabric_label(self) -> tuple[str, Optional[str]]:
        """Read the server's fabric label. Returns ``(outcome, label)``; outcome is one of

        * ``"ok"`` — ``label`` is the server's current label;
        * ``"unsupported"`` — the server answered InvalidCommand: it has no ``get_fabric_label``;
        * ``"malformed"`` — it answered, but not with ``{"fabric_label": <str>}``;
        * ``"failed"`` — the read itself failed (connection, timeout, any other error code).

        Kept apart because they mean different things: only "ok" tells us what the label is.
        """
        try:
            result = await self.matter.get_fabric_label()
        except Exception as exc:  # pylint: disable=broad-except
            if protocol.is_unknown_command(exc):
                self.logger.debug("get_fabric_label not supported (matter-server older than 1.2.2?): %s: %s",
                                  type(exc).__name__, exc, exc_info=True)
                return "unsupported", None
            self.logger.debug("could not read the fabric label: %s: %s", type(exc).__name__, exc, exc_info=True)
            return "failed", None
        label = protocol.parse_fabric_label(result)
        if label is None:
            self.logger.debug("get_fabric_label answered with an unusable result: %r", result)
            return "malformed", None
        return "ok", label

    async def _assert_fabric_label(self) -> None:
        """Name the Indigo fabric on devices (matter-server's default label is
        'HomeAssistant' — vendor apps would list us as Home Assistant).

        The label is read with ``get_fabric_label`` (``server_info`` has no such key, #397).
        Sent only when it differs: set_default_fabric_label pushes UpdateFabricLabel to every
        connected node, so re-asserting an unchanged label on each reconnect would be
        pointless per-device writes. After a set the label is read back, because the server
        answers success without applying it when it is pinned by ``--default-fabric-label``
        or owned by another connection; that is warned about once per (desired, kept) label
        pair, and the pair is not re-sent on later connects either.

        Read outcomes (see :meth:`_read_fabric_label`): unsupported (older server) falls back
        to the old behaviour, a set on every connect; an unusable-shape answer sets until one
        set succeeds, then not again this run; a failed read sends nothing. In every case
        where the label could not be verified nothing is logged at info, since nothing is
        known to have changed.

        Cosmetic — nothing here may raise, so it can never block the reconcile that follows.
        """
        desired = str(self.pluginPrefs.get("fabricLabel", "Indigo")).strip()[:32] or "Indigo"
        try:
            outcome, current = await self._read_fabric_label()
            if outcome == "ok" and current == desired:
                self.logger.debug('fabric label already "%s"', desired)
                return
            if outcome == "failed":
                return
            if outcome == "ok" and (desired, current) in self._fabric_label_unapplied_reported:
                self.logger.debug('fabric label "%s" was refused before (matter-server keeps "%s"); not re-sent',
                                  desired, current)
                return
            if outcome == "malformed" and self._fabric_label_blind_set_done:
                return
            try:
                await self.matter.set_default_fabric_label(desired)
            except Exception as exc:  # pylint: disable=broad-except
                self.logger.debug("could not set fabric label: %s: %s", type(exc).__name__, exc, exc_info=True)
                return
            if outcome == "malformed":
                self._fabric_label_blind_set_done = True
            if outcome != "ok":
                self.logger.debug('fabric label "%s" sent but could not be verified (%s)', desired, outcome)
                return
            outcome, applied = await self._read_fabric_label()
            if outcome != "ok":
                self.logger.debug('fabric label "%s" sent but could not be read back', desired)
            elif applied == desired:
                self.logger.info('fabric label set to "%s" (was "%s")', desired, current)
            elif (desired, applied) not in self._fabric_label_unapplied_reported:
                self._fabric_label_unapplied_reported.add((desired, applied))
                self.logger.warning(
                    'fabric label: matter-server accepted the request to set "%s" but the label is still "%s". '
                    "It is probably pinned by matter-server's --default-fabric-label option, or owned by "
                    "another connection.", desired, applied)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: the label is cosmetic and this runs BEFORE _resync's own try —
            # raising here would mean no reconcile at all. Level chosen deliberately in
            # d91573e ("Cosmetic: failure logs at debug, never blocks reconcile") and
            # pinned by test_fabric_label_set_failure_does_not_block_reconcile.
            self.logger.debug("fabric label check failed: %s: %s", type(exc).__name__, exc, exc_info=True)

    def _warn_if_server_outdated(self) -> None:
        """Say once if the running matter-server is behind (or ahead of) this release's pin (#75).

        Upgrading the plugin never upgrades matter-server (only the install menu item does),
        so a stale server otherwise looks healthy. Managed (local) mode: an older server gets a
        WARNING naming the backup and install menu items. Unmanaged (remote) mode: an INFO line
        instead, because the plugin cannot upgrade a server it does not run. A newer server
        gets an INFO in both modes; an unreadable version gets one WARNING. Advisory: a failure
        here is logged with its traceback but must never block the reconcile that follows.
        """
        try:
            info = self.matter.server_info or {}
            raw = info.get("sdk_version")
            drift = version_drift(raw)
            if drift is None:
                if ("?", str(raw)) not in self._drift_reported:
                    self._drift_reported.add(("?", str(raw)))
                    self.logger.warning(
                        "could not read the matter-server version from %r; the version check is skipped "
                        "until it can be read", raw)
                return
            running, pinned, status = drift
            if status == "current" or (running, pinned) in self._drift_reported:
                return
            self._drift_reported.add((running, pinned))
            if status == "older" and self.server_process is not None:
                self.logger.warning(
                    "the running matter-server is %s but this plugin release is built for %s; upgrading the "
                    "plugin does not upgrade matter-server. Run Plugins ▸ Matter ▸ %s, then Plugins ▸ Matter ▸ %s "
                    "to update it", running, pinned, BACKUP_MENU, INSTALL_MENU)
            elif status == "older":
                self.logger.info(
                    "matter-server at %s is %s; this plugin release is built for %s. The plugin does not "
                    "manage that server, so upgrade it where it runs",
                    getattr(self.matter, "uri", "?"), running, pinned)
            else:
                self.logger.info(
                    "the running matter-server is %s, ahead of %s, the version this plugin release installs",
                    running, pinned)
        except Exception:  # pylint: disable=broad-except
            self.logger.exception("could not check the matter-server version; the check is skipped this start")

    async def _resync(self) -> None:
        """Reconcile matter nodes ↔ Indigo devices. Driven by the WS client's
        on_connect, so it runs on the first connect and again on every reconnect
        (recovers state + clears 'unreachable' after a drop / sleep-wake)."""
        # A successful (re)connect means any expected-restart window has served its
        # purpose — close it so a LATER crash isn't wrongly suppressed as "restarting".
        self._restart_expected_until = 0.0
        await self._assert_fabric_label()
        self._warn_if_server_outdated()
        try:
            nodes = await self.matter.get_nodes() or []
            detailed = []
            for node in nodes:
                if isinstance(node, dict) and "endpoints" in node:
                    detailed.append(node)
                else:
                    node_id = node.get("node_id") if isinstance(node, dict) else node
                    detailed.append(await self.matter.get_node(node_id))
            self.device_sync.reconcile_all(detailed)
            self.logger.info("reconciled %d Matter node(s)", len(detailed))
        except Exception as exc:  # pylint: disable=broad-except
            # _resync is the sole reconcile path (first connect + every reconnect);
            # keep the traceback so a first-connect failure (user sees no devices)
            # is debuggable. On failure nothing is cleared (reconcile_all never ran).
            self.logger.warning("resync incomplete: %s", exc, exc_info=True)

    def _on_disconnected(self) -> None:
        """matter-server connection dropped — devices are unreachable until reconnect."""
        self.device_sync.mark_all_unreachable()

    def _on_server_unreachable(self, attempts: int) -> None:
        """Managed mode: matter-server still unreachable after several attempts.

        The WS client only sees "connection refused"; the real reason is in the
        server's own stderr. Surface a tail of it (or a not-installed hint) into the
        Indigo log so users don't have to hunt for ~/Library/Logs/indigo-matter.
        Fired once per failure streak by the client, so this never spams.

        Deliberately does NOT attempt a mid-run self-heal here. An earlier version of
        this method did (sweep the storage lock, then restart), but #354's stale-lock
        sweep already runs at every plugin start — which is after every reboot, the
        case that matters — so a SECOND sweep triggered mid-run only added a way to
        race the fabric restore and the Restart menu, for a case (a stray dying
        between one plugin start and the next) narrow enough that a days-old FATAL
        line in the append-only err log could trigger it. Restart the Matter
        controller (Plugins ▸ Matter) still runs the sweep on demand.
        """
        sp = self.server_process
        if sp is None:
            return
        if self._restart_expected():
            # We deliberately restarted it — this outage is expected, not a crash. But
            # DEFER, don't drop: re-arm the client so if the server never comes back the
            # real error still surfaces on a later cycle (past the window). _resync
            # clears the window on a successful reconnect, so this only persists on an
            # actually-failing restart.
            if not self._restart_notice_shown:
                self.logger.info("matter-server is restarting; reconnecting…")
                self._restart_notice_shown = True
            if self.matter is not None:
                self.matter.rearm_failure_diagnostic()
            return
        tail = sp.tail_error_log()
        dropped_after = getattr(self.matter, "dropped_after", None)
        if isinstance(dropped_after, (int, float)):
            # It connected and handshook every cycle, then dropped within
            # MIN_HEALTHY_UPTIME: "not responding" and "may not be installed" would
            # send the user to reinstall a server that is plainly there.
            self.logger.error(
                "matter-server keeps dropping the connection within %d s of connecting (%d times "
                "in a row).%s", MIN_HEALTHY_UPTIME, attempts,
                f" Recent matter-server errors:\n{tail}" if tail else
                " Its error log is empty; check ~/Library/Logs/indigo-matter/matter-server.log")
            return
        # preflight(probe=False): no subprocess on the loop, and the reason the agent was
        # refused (node too old / not found / package missing) beats guessing from the log.
        problem = sp.preflight(probe=False)
        if problem:
            self.logger.error("matter-server cannot start: %s", problem)
            return
        if tail:
            # describe_fatal_cause() is a single quick `ps -p` at most — cheap enough
            # to do inline, same as the tail_error_log() file read just above.
            # ws_json_client's own _maybe_report_repeated_failure already catches
            # whatever this callback raises, so a classifier escaping wouldn't kill
            # reconnection either way — but it WOULD cost the user the tail
            # diagnostic line below, which is the one thing here that always works.
            # So it is still caught here, loudly (not at debug): a broken classifier
            # is itself worth knowing about, not just quietly falling back from.
            try:
                cause = sp.describe_fatal_cause()
            except Exception as exc:  # pylint: disable=broad-except
                self.logger.warning("could not classify matter-server's fatal error: %s",
                                    exc, exc_info=True)
                cause = None
            hint = f"\n{cause.message}" if cause is not None and cause.kind == "storage-lock" else ""
            self.logger.error(
                "matter-server is not responding after %d attempts and appears to be "
                "crashing. Recent matter-server errors:\n%s%s", attempts, tail, hint,
            )
        else:
            self.logger.error(
                "matter-server is not responding after %d attempts and its error log is "
                "empty — it may not be installed (checked %s). Use Plugins ▸ Matter ▸ "
                "Install/update the Matter controller (matter-server), then restart the "
                "plugin.",
                attempts, sp.project_dir,
            )

    def _expect_restart(self) -> None:
        """Open the ~30s window during which a client outage is treated as an expected
        restart (see :meth:`_on_server_unreachable`), not a crash.

        MONOTONIC (#340 review), like the bridge twin and like the WS client's
        own backoff clock: the deadline is never compared against anything
        persisted, and on a wall clock a backwards NTP step — macOS *steps* a
        large offset rather than slewing it, which is what a Mac waking with RTC
        drift does — would extend the window by the size of the step. A 5-minute
        correction would turn 30s of quieting into 5.5 minutes of it.
        """
        self._restart_expected_until = time.monotonic() + 30
        self._restart_notice_shown = False

    def _restart_expected(self) -> bool:
        """Whether we are inside the window :meth:`_expect_restart` opened.

        The single reader of ``_restart_expected_until``, because it now has two
        consumers — this class's own crash diagnostic and (issue #340) the WS
        client's per-attempt reconnect logging, which is handed this method as
        its ``outage_expected`` seam. Every path that disarms the window still
        does so by zeroing the deadline, so both consumers go loud together.
        """
        return time.monotonic() < self._restart_expected_until

    def runConcurrentThread(self) -> None:
        """Watchdog only — no I/O. Surfaces connectivity; reconnect is owned by
        the WS client's own backoff loop."""
        try:
            while True:
                self._health_tick()
                self.sleep(15)
        except self.StopThread:
            pass

    def _health_tick(self) -> None:
        # First, and before the early return: it needs no runtime, and a dead runtime means
        # no reconcile will ever open flagging (#405).
        self._flush_unread_flags_tick()
        if self.runtime is not None and not self.runtime.is_running:
            self.logger.warning("async runtime is not running")
            return
        if self.matter is not None and not self.matter.connected:
            ticks = getattr(self, "_disconnect_ticks", 0) + 1
            # A halt does not count: the minute is counted from the revival, else
            # `ticks == 4` below could never match again after a long halt.
            self._disconnect_ticks = 0 if self.matter.halted else ticks
            # debug each ~15s tick, but warn once it's been down ~1 min so a
            # never-connecting matter-server is visible in the log, not buried.
            if self.matter.halted:
                # A halt is permanent (the client will not retry on its own), so the
                # "still not connected" text below would read as transient. Said once
                # per halt, whatever the tick count: the counter keeps running while
                # disconnected, so the halt can land at any tick.
                if not self._matter_halted_reported:
                    self._matter_halted_reported = True
                    # Restart/install only exist for a server this plugin manages.
                    managed = getattr(self, "server_process", None) is not None
                    way_back = (
                        "Once the cause is fixed, Plugins ▸ Matter ▸ Restart the Matter controller "
                        "(or a finished install/update) tries again" if managed
                        else "Once the cause is fixed, restart matter-server yourself, then reload the plugin")
                    self.logger.warning(
                        "matter-server connection is HALTED (%s) and will not retry on its own; "
                        "see the earlier error. %s",
                        self.matter.halted_reason or "no reason recorded", way_back)
            else:
                self._matter_halted_reported = False
                if ticks == 4:
                    self.logger.warning("matter-server still not connected after ~1 min")
                else:
                    self.logger.debug("matter-server not currently connected")
        else:
            self._disconnect_ticks = 0
            self._matter_halted_reported = False
        # The export side keeps its OWN counter (E1 audit note): the two clients
        # talk to different processes and fail independently, so a shared streak
        # counter would let a healthy bridge silence a dead matter-server, or
        # the reverse.
        if self.export_bridge is not None:
            self.export_bridge.health_tick()
        self._resubscribe_tick()
        self._port_conflict_tick()

    def _flush_unread_flags_tick(self) -> None:
        """Fallback for #405: flag the setting states a start-up deferred when no reconcile
        has completed after ``UNREAD_FLAG_WAIT``. Never lets a failure stop the tick."""
        try:
            self.device_sync.flush_pending_unread_flags()
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.warning("could not flag the unread setting states (%s)", exc, exc_info=True)

    def _port_conflict_tick(self) -> None:
        """Periodically re-check that our launchd-managed processes still own their
        ports (#182), and — for whichever of them just (re)bootstrapped — once their
        bind window has passed rather than waiting for the next slow-interval pass
        (#187, ``LaunchAgent.due_for_bootstrap_verification``).

        ``_apply`` already checks this, but only when something calls
        ``ensure_installed()`` — plugin startup or a menu action. The jarvis incident
        developed BETWEEN reloads and ran four days: launchd respawns matter-server on
        its own, and a rival can take the port at any moment, neither of which goes
        through that path. Worse, the plugin's other health signal cannot see it
        either, because the WS client is happily *connected* — to the wrong server.
        Without this tick the diagnosis only ever fires when someone was already about
        to intervene.

        Checks BOTH agents this plugin can manage: the controller (``server_process``)
        and the export bridge node (``bridge_process`` — before #187 only the
        controller was polled, so a bridge that lost its port race went undetected for
        as long as nothing else happened to reload it).
        """
        self._check_agent_port_conflict(
            getattr(self, "server_process", None), "_next_port_check", "_last_port_conflict")
        self._check_agent_port_conflict(
            getattr(self, "bridge_process", None),
            "_next_bridge_port_check", "_last_bridge_port_conflict")

    def _check_agent_port_conflict(self, agent, next_attr: str, last_attr: str) -> None:
        """One LaunchAgent's contribution to :meth:`_port_conflict_tick` (#182/#187).

        Runs on its own slow cadence (it shells out to lsof/ps) and logs only when the
        verdict CHANGES, so a standing conflict is one line rather than 240 an hour —
        except a pending post-bootstrap verification, which runs regardless of that
        cadence gate, because #187 exists precisely to catch a lost bind race sooner
        than the next scheduled pass.

        **Review finding: "clear on any non-raising call" was wrong.** A due
        verification's ``port_conflict_report()`` answers ``None`` for THREE
        different situations — healthy, the process is too young to judge, and the
        managed job has NO pid at all — and the old code cleared the flag on all
        three alike. That last one IS the #187 fault: bootstrap succeeded, the
        process then lost the port bind race and exited, and nothing was ever
        logged. A due verification is now resolved via
        :meth:`~launch_agent.LaunchAgent.post_bootstrap_verdict`, which tells the
        three apart, and cleared (compare-and-clear, via the exact deadline token
        this call observed) only once a real verdict — conflict, dead, or
        healthy — has been rendered; "too young to tell" leaves it armed for the
        next tick to retry. A verification that keeps failing to reach a verdict
        (a raising report, or a process that never resolves) is bounded: past
        ``2 * STARTUP_GRACE_SECONDS`` since it was armed it is disarmed with a
        single warning instead — at most ~16 probes on the 15s watchdog cadence.
        """
        # getattr for the same reason _disconnect_ticks above uses it: this runs on the
        # watchdog thread, and a diagnostic must never be the thing that kills the
        # health loop if it is reached before/without full construction.
        if agent is None:                    # not managed this session: not ours to police
            return
        now = time.monotonic()
        due_token = agent.due_for_bootstrap_verification()
        if due_token is not None and now > due_token + 2 * STARTUP_GRACE_SECONDS:
            agent.clear_bootstrap_verification(due_token)
            self.logger.warning(
                "post-bootstrap port verification for %s could not conclude within %.0fs of "
                "its bootstrap, so it has been abandoned rather than retried forever. This does "
                "NOT mean %s is unhealthy — only that the check itself never reached a verdict "
                "(e.g. every port-conflict probe raised). The regular %.0fs interval check "
                "below still polices this agent.",
                agent.spec.package, 2 * STARTUP_GRACE_SECONDS, agent.spec.package,
                PORT_CONFLICT_CHECK_INTERVAL,
            )
            setattr(self, next_attr, now + PORT_CONFLICT_CHECK_INTERVAL)
            return
        # A standing start-up loop report (#374) is re-checked every tick, so its end is
        # announced as soon as the controller serves again, not up to an interval later.
        if (due_token is None and now < getattr(self, next_attr, 0.0)
                and RESPAWN_LOOP_PHRASE not in (getattr(self, last_attr, None) or "")):
            return
        setattr(self, next_attr, now + PORT_CONFLICT_CHECK_INTERVAL)
        try:
            conflict = agent.port_conflict_report()
        except Exception as exc:  # pylint: disable=broad-except
            # a diagnostic must never kill the watchdog
            self.logger.debug("port conflict check failed: %s", exc)
            return  # leave any pending #187 verification armed; the next tick retries
        if conflict == RESPAWN_UNDECIDED:
            # #374: a suspected respawn loop, or a sample that could not be read in the
            # middle of one. Not healthy and not yet a report: leave the remembered
            # report, any armed verification (the agent armed one) and the log alone.
            return
        if due_token is not None:
            if conflict:
                agent.clear_bootstrap_verification(due_token)  # a verdict; the error path below logs it
            else:
                verdict = agent.post_bootstrap_verdict()
                # A DEAD verdict counts only while the check is STILL armed for this very
                # token: a deliberate stop that landed while the report above was running
                # disarms it, and the missing pid is then the user's doing, not a failed
                # bootstrap (#366). Disarmed, it falls through and logs nothing.
                if verdict == VERDICT_DEAD and agent.due_for_bootstrap_verification() == due_token:
                    cause_text = _dead_verdict_cause_text(agent)
                    self.logger.error(
                        "%s did not survive its own bootstrap: bootstrap succeeded, but the "
                        "managed job now has no pid at all — %s. See %s.",
                        agent.spec.package, cause_text,
                        os.path.join(agent.log_dir, agent.spec.err_log),
                    )
                    agent.clear_bootstrap_verification(due_token)
                elif verdict in (VERDICT_CONFLICT_FREE, VERDICT_RESPAWNING):
                    # RESPAWNING (issue #374) is normally already the report above; if a
                    # loop only showed up on this second launchd read, the next interval
                    # check reports it. Either way waiting cannot end it, so never let it
                    # run on into the "abandoned" warning.
                    agent.clear_bootstrap_verification(due_token)
                # else VERDICT_PENDING: too young (or unknowable) to render a verdict yet —
                # leave the flag armed so the next tick retries.
        self._log_report_change(agent, last_attr, conflict)

    def _log_report_change(self, agent, last_attr: str, conflict: Optional[str]) -> None:
        """Log *conflict* only if it differs from the last one logged for this agent."""
        previous = getattr(self, last_attr, None)
        if conflict == previous:
            return
        if conflict:
            self.logger.error(conflict)
        elif previous:
            # Gated (#187 review, #374): port_conflict_report() also goes quiet when the
            # managed job has NO pid at all — the dead-process branch above already reported
            # that, and it is the opposite of resolved. See _resolved_text.
            text = _resolved_text(agent, previous)
            if text is None:
                return
            if text:
                self.logger.info("%s", text)
        setattr(self, last_attr, conflict)

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------
    def validatePrefsConfigUi(self, valuesDict):  # noqa: N802
        """Check the remote matter-server host, port and path (remote mode only).

        Nothing is dropped silently (#77): if cleaning the host removed a pasted
        scheme, port or path, the cleaned host goes back into the field and the
        save is refused with a message naming what was removed, so the user
        checks the port field themselves. Local mode ignores all three fields,
        so it is never validated.
        """
        location = str(valuesDict.get("serverLocation", "local")).strip().lower()
        if location != "remote":
            return (True, valuesDict)
        errors = indigo.Dict()
        raw_host = str(valuesDict.get("matterServerHost", "") or "")
        host = sanitize_host(raw_host)
        valuesDict["matterServerHost"] = host
        removed = removed_from_host(raw_host)
        problem = host_problem(host) if host else ""
        if not host:
            errors["matterServerHost"] = "Enter the hostname or IP of the computer running matter-server."
        elif problem:
            errors["matterServerHost"] = (
                f'The host "{host}" cannot work: {problem}. Enter only the hostname or IP.')
        elif removed:
            errors["matterServerHost"] = (
                f"The host field takes only a hostname or IP. Removed {removed}; check the port "
                "and path fields below, then save again.")
        port = str(valuesDict.get("matterServerPort", "") or "").strip()
        # Blank means the 5580 default (pref_str), so only a non-blank port is checked.
        if port and not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
            errors["matterServerPort"] = "The port must be a whole number from 1 to 65535."
        path = str(valuesDict.get("matterServerPath", "") or "").strip()
        if path and not path.startswith("/"):
            valuesDict["matterServerPath"] = "/" + path
        if len(errors):
            return (False, valuesDict, errors)
        return (True, valuesDict)

    def getPrefsConfigUiValues(self):  # noqa: N802
        """Seed the plugin config dialog, computing the PRD §5.5 export readout.

        Indigo has no dynamic labels, so the readout is a **read-only textfield**
        written here — the same shape the export dialog's status line already
        uses. Every value comes from state the plugin already holds (the last
        attach or 15-second status poll, and the §5 fabric events); nothing here
        does I/O, because this runs while the dialog is opening.
        """
        values = indigo.Dict(self.pluginPrefs)
        values["exportReadout"] = self._export_readout()
        return (values, indigo.Dict())

    # Indigo 2025.2's PluginBase carries snake_case aliases for the ConfigUI
    # pre-population callbacks alongside the camelCase names, and which one it
    # dispatches on is not documented. Both are defined so the readout cannot be
    # silently empty on a build that prefers the other spelling.
    def get_prefs_config_ui_values(self):
        return self.getPrefsConfigUiValues()

    def _export_readout(self) -> str:
        """One line describing the Matter bridge for the config dialog (PRD §5.5).

        What the PRD asks for is *which* ecosystems hold a fabric and whether a
        window is open — not slot arithmetic. matter.js allows 254 fabrics, so
        the count is never the interesting number; the identity of the peers is,
        because "why has Alexa stopped working" is answered by seeing that Alexa
        is not in this list.
        """
        bridge = self.export_bridge
        if bridge is None:
            return "Plugin still starting."
        exported = len(self.exports) if self.exports is not None else 0
        if not bridge.enabled:
            return f"Export is switched off. {exported} device(s) would be exported."
        if not bridge.active:
            return (f"{exported} device(s) exported; the bridge node is not running."
                    if exported else "Nothing is exported yet, so the bridge node is not running.")
        # ⊗ `active` means "a client OBJECT exists" — it is set the moment the
        # engine builds one and stays set through every reconnect attempt. Read as
        # "the bridge node is running", it told a user whose node had been
        # crash-looping for a day "3 device(s) exported. Paired with: Apple",
        # which is the readout PRD §5.5 exists to make impossible. The client's
        # own socket state is the fact; `attached` narrows it further, because a
        # connected-but-refusing node (§1.1) serves no accessories at all.
        client = bridge.client
        if client is None or not getattr(client, "connected", False):
            return (f"{exported} device(s) exported, but the plugin is NOT connected to the bridge "
                    f"node — exported accessories are unavailable right now. See the Event Log.")
        fabrics = bridge.fabrics
        if fabrics is None:
            return f"{exported} device(s) exported; not yet connected to the bridge node."
        paired = ", ".join(bridge_health.describe_fabric(f) for f in fabrics) or "nothing yet"
        # Said as "last reported" because it is: this list is the one the last
        # attach or §5 event left behind, deliberately not a WS round trip (this
        # runs while the dialog is opening). An ecosystem that dropped us a
        # second ago is still in it.
        window = self._window_readout(bridge)
        serving = ("" if getattr(client, "attached", False) else
                   " The node is connected but not serving accessories — see the Event Log.")
        return (f"{exported} device(s) exported. Paired with (last reported): {paired}."
                f"{serving}{window}")

    @staticmethod
    def _window_readout(bridge) -> str:
        """The pairing-window sentence, or "" — and never a window that has passed.

        ⊗ ``window_expires_at`` is set by the pairing menu and cleared only by
        the §5 ``window_closed`` event, which the node does not send on shutdown.
        So a node that was restarted (or a plugin that was) left the timestamp
        standing and the readout claimed an open window indefinitely — including
        for a time hours in the past. Comparing it against now costs one parse
        and turns a permanent false claim into an expiry the user can read.
        """
        raw = getattr(bridge, "window_expires_at", None)
        if not raw:
            return ""
        try:
            # The node sends RFC 3339 with a `Z`; `fromisoformat` learned `Z` in
            # 3.11 but the substitution costs nothing and works on 3.10 too.
            expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            # Unparseable: report it as-is rather than dropping it. A timestamp
            # we cannot compare is still the only thing we know.
            return f" A pairing window was opened, expiring {raw}."
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= datetime.now(timezone.utc):
            return (f" The last pairing window expired at {raw} — open a new one with "
                    "Plugins ▸ Matter ▸ Pair Matter Bridge….")
        return f" A pairing window is open until {raw}."

    def closedPrefsConfigUi(self, valuesDict, userCancelled):  # noqa: N802
        if userCancelled:
            return
        self.debug = bool(valuesDict.get("verboseLogging", False))
        # The connection + managed server are wired once in startup from a prefs
        # snapshot, so a changed location/host only takes effect on reload.
        self.logger.info(
            "matter-server settings saved — reload the plugin (or Plugins ▸ Matter ▸ "
            "Restart the Matter controller) to apply them"
        )
        # Export is the exception: its switch and its ports are read on every
        # connect, and the ONE change a user expects to act immediately is
        # ticking or unticking "Enable Matter export". Re-running the transition
        # applies it without a reload — and, because the transition is the same
        # code the allow-list uses, it also brings the agent up or down.
        #
        # This call is the ONLY thing that makes that switch act without a plugin
        # reload, which is what PluginConfig.xml promises the user in prose. It
        # is three lines with no local symptom if they go, so it has its own test
        # (⊗ `test_saving_config_applies_the_export_switch_immediately`).
        if self.export_bridge is None:
            self.logger.debug(
                "Matter bridge: the export engine is not running, so the export switch will take "
                "effect when the plugin next starts.")
            return
        try:
            self.export_bridge.exports_changed()
        except Exception as exc:  # pylint: disable=broad-except
            # A bare traceback here reads as a crash in "save settings". Say what
            # did not happen and what to do instead — the prefs ARE saved.
            self.logger.error(
                "Matter bridge: your settings were saved, but applying the export switch "
                "immediately FAILED (%s). Reload the plugin to apply it.", exc)
            self.logger.exception(exc)

    # ------------------------------------------------------------------
    # Device lifecycle
    # ------------------------------------------------------------------
    def validateDeviceConfigUi(self, valuesDict, typeId, devId):  # noqa: N802
        """Reject changing a Matter device's Indigo type (issue #58).

        Indigo's Edit Device dialog always offers the plugin's full Type menu
        and a plugin cannot remove it — but Matter device types are derived
        from the node's clusters at creation. A manual change desyncs the
        device: the next reconcile creates a duplicate of the correct type,
        and the re-typed device becomes a zombie whose actions target clusters
        the node does not implement. ``createdTypeId`` is stamped into props at
        creation (and healed onto older devices at reconcile); absence of the
        stamp (e.g. a manually created device) allows the save.

        Also strips ``matterNode``'s ``lastSurveySummary`` field from
        ``valuesDict`` (issue #204 review) — Indigo persists EVERY ConfigUI
        field into pluginProps on Save, readonly included, so left alone the
        display-only survey summary would become a stored prop that churns on
        every Save (Devices.xml's claim that it is "never a stored prop" was
        aspirational, not true, until this strip). Two costs, not one: the
        persisted copy goes stale the moment the real answer changes
        elsewhere, AND — the one that matters for fix E above — a prop churn
        is a comm restart, so a Save on this dialog alone would re-fire
        ``deviceStartComm`` for a reason with nothing to do with the device's
        actual settings. ``settings_report.SurveyLog`` already made this exact
        call for its own store (kept in pluginPrefs rather than per-device
        props, see its docstring); this is the same call applied to this
        field's per-device echo of that store.
        """
        if typeId == "matterNode":
            # indigo.Dict has no `pop` (issue #366)
            if "lastSurveySummary" in valuesDict:
                del valuesDict["lastSurveySummary"]
        # A dialog-only marker (#388), like lastSurveySummary: never a stored prop.
        for dialog_only in ("settingsStale", "settingsErrorShown", "settingsErrorText"):
            if dialog_only in valuesDict:
                del valuesDict[dialog_only]
        created = ""
        try:
            created = indigo.devices[devId].pluginProps.get("createdTypeId", "")
        except KeyError:
            pass  # brand-new device — nothing to protect yet
        if created and typeId != created:
            errors = indigo.Dict()
            errors["showAlertText"] = (
                "Matter device types are derived from the device itself and "
                f"cannot be changed (this device was created as '{created}'). "
                "If the device is wrong, delete it and reload the plugin — it "
                "will be recreated from the node's clusters."
            )
            return (False, valuesDict, errors)
        # Writable device settings (issue #186). Bounds only — cheap, and this
        # runs on the Indigo UI thread. The write itself is deliberately deferred
        # to closedDeviceConfigUi, because a write plus its read-back against a
        # sleepy Thread device is seconds and would freeze the dialog.
        if not settings_for_type(typeId):
            return (True, valuesDict)  # most types declare none — nothing to look up
        seeds = _usable_seeds(self, devId)
        limits = self._setting_limits_lookup(valuesDict)
        lists = self._setting_attribute_list_lookup(valuesDict)
        known = self._has_matter_node(valuesDict)
        if seeds is None:
            # The dialog's starting values are unknown (never opened since the plugin
            # started, or two dialogs share the device): nothing can be called an
            # edit, and closedDeviceConfigUi will write nothing. If a field looks edited
            # while two dialogs are open, say so HERE, where the user can act on it.
            slot = vars(self).get("_dialog_seeds", {}).get(devId)
            if slot is not None and slot["ambiguous"]:
                candidates = device_settings.candidate_edits(
                    typeId, valuesDict, limits, lists, known, self._device_states(devId))
                if candidates:
                    errors = indigo.Dict()
                    for setting in candidates:
                        errors[device_settings.error_field(setting, valuesDict)] = (
                            "This device's settings are open in another window, so this cannot "
                            "be saved safely. Close both windows and reopen the device.")
                    return (False, valuesDict, errors)
            return (True, valuesDict)
        setting_errors = device_settings.validate_settings(
            typeId, valuesDict, limits, lists, known,
            states=self._device_states(devId),
            primed=self._setting_primed_lookup(devId), seeds=seeds)
        # An edit that cannot be sent is refused HERE, where the user sees it, rather
        # than failing after the dialog has closed.
        edited = device_settings.edited_settings(typeId, valuesDict, limits, lists, known, seeds)
        if edited:
            if not _matter_connected(self):
                reason = "Not connected to matter-server, so this cannot be written now. "
            else:
                reachable = _unreachable_state(devId, self.logger)
                if reachable is None:
                    reason = ("Could not tell whether this device is reachable, so this cannot be "
                              "written now. ")
                elif reachable:
                    reason = "This device is unreachable, so this cannot be written now. "
                else:
                    reason = ""
            if reason:
                # On the field the user can SEE, with advice that fits that control.
                setting_errors.update(device_settings.unwritable_errors(edited, valuesDict, reason))
        # A value equal to an OLDER dialog's seed cannot be told apart from that dialog
        # saved untouched; closedDeviceConfigUi would drop it, so refuse it here instead.
        slot = vars(self).get("_dialog_seeds", {}).get(devId)
        superseded = [] if slot is None else slot.get("superseded", [])
        if superseded:
            try:
                planned = device_settings.planned_writes(
                    typeId, valuesDict, self._device_states(devId), limits, lists, known,
                    primed=self._setting_primed_lookup(devId), seeds=seeds)
            except Exception:  # pylint: disable=broad-except
                # closedDeviceConfigUi's backstop still drops such a value, with a warning
                self.logger.warning("%s: could not check the settings against older windows",
                                    _device_log_name(devId), exc_info=True)
                planned = []
            for plan in planned:
                if _matches_superseded(plan, valuesDict, superseded):
                    setting_errors.setdefault(device_settings.error_field(plan.setting, valuesDict), (
                        "This value matches what an older settings window for this device "
                        "started with, so it cannot be told apart from a stale save. Close this "
                        "window, reopen the settings and set it again."))
        if setting_errors:
            errors = indigo.Dict()
            for field, message in setting_errors.items():
                errors[field] = message
            return (False, valuesDict, errors)
        return (True, valuesDict)

    # ------------------------------------------------------------------
    # Writable device settings — the Edit Device dialog (issue #186)
    # ------------------------------------------------------------------

    def _setting_primed_lookup(self, dev_id):
        """``key -> has this device's reading of that setting landed this run?``

        Fails SAFE: if the answer cannot be had, a setting reads as not-yet-read
        (blank field, nothing assumed), never as a trusted value.
        """
        def primed(key) -> bool:
            try:
                return bool(self.device_sync.setting_primed(dev_id, key))
            except Exception as exc:  # pylint: disable=broad-except
                # not-read is the safe answer: a blank field, not a wrong number
                self.logger.debug("could not tell whether %s of device %s was read: %s",
                                  key, dev_id, exc)
                return False
        return primed

    def _setting_unread_label_lookup(self, dev_id):
        """``key -> label of the unread row when the device reported a value the setting cannot
        hold (#441), else None``. Fails SAFE: any failure is the ordinary label (UI thread)."""
        def label(key):
            try:
                record = self.device_sync.setting_unrepresentable(dev_id, key)
                return None if record is None else device_settings.unrepresentable_label(record[0])
            except Exception as exc:  # pylint: disable=broad-except
                self.logger.debug("could not tell what %s of device %s reported: %s", key, dev_id, exc)
                return None
        return label

    @staticmethod
    def _has_matter_node(props) -> bool:
        """Is there a Matter node behind this Indigo device yet?

        Explicit because it used to be emergent: with every setting taking its
        bounds from a device attribute, "no node" made the bounds unresolvable
        and nothing was offered. Spec-fixed bounds resolve with no device at
        all, so a never-reconciled relay was shown a full settings section it
        could not save and which threw on the way out.
        """
        node_id = str(props.get("nodeId") or "").strip()
        endpoint_id = props.get("endpointId")
        if not node_id or endpoint_id in (None, ""):
            return False
        try:
            int(node_id)
            int(endpoint_id)
        except (TypeError, ValueError):
            return False
        return True

    def _survey_summary_for(self, props) -> str:
        """The matterNode Edit Device dialog's read-only survey field (issue
        #204): what settings_report's on-demand/automatic survey last found
        for THIS node, or "Not yet surveyed." The SurveyLog itself stays in
        pluginPrefs (settings_report.SurveyLog's docstring); this only reads
        its answer back.
        """
        node_id = str(props.get("nodeId") or "").strip()
        if not node_id or self.device_sync is None or self.device_sync.survey_log is None:
            return settings_report.describe_fingerprint(None)
        try:
            fingerprint = self.device_sync.survey_log.fingerprint_for(int(node_id))
        except (TypeError, ValueError):
            return settings_report.describe_fingerprint(None)
        return settings_report.describe_fingerprint(fingerprint)

    def _log_setting_skips(self, dev_id):
        """An ``on_skip`` sink that says out loud what was withheld and why.

        Both bugs that shipped on this branch presented as "the feature is
        missing" because a setting was dropped in silence. DEBUG is not enough —
        it is off by default, so the one clue is at a level the affected user
        does not have on.
        """
        def note(setting, reason):
            if (reason.startswith(device_settings.NO_ATTRIBUTE_LIST_REASON)
                    and not _connected_and_reconciled(self, dev_id)):
                # No reconcile has cached this device's capabilities yet (the plugin
                # is not connected, or has not read this node since it started): that
                # says nothing about the DEVICE, so say it once rather than per
                # setting. Once connected and reconciled the per-setting reason below
                # applies, so a device that never reports an AttributeList is
                # diagnosable.
                told = vars(self).setdefault("_settings_pending_told", set())
                if dev_id not in told:
                    told.add(dev_id)
                    self.logger.info(
                        "%s: device settings will appear once the plugin has connected "
                        "to matter-server and read the device", _device_log_name(dev_id))
                return
            self.logger.info('%s: "%s" not offered — %s',
                             _device_log_name(dev_id), setting.label, reason)
        return note

    def _setting_limits_lookup(self, props):
        """A ``(cluster, attribute) -> raw limits`` lookup for one device.

        Closes over the device's node/endpoint so the pure settings layer never
        has to know what a node id is. Reads props rather than the Indigo device
        so it works while a dialog is open on a device that has none of this
        saved yet. A device with no node yet yields a lookup answering None to
        everything — but that is NOT what stops settings being offered: settings
        with spec-fixed bounds resolve without any device read, so the gate is
        the explicit :meth:`_has_matter_node` check, not this lookup's answers.
        """
        node_id = props.get("nodeId")
        endpoint_id = props.get("endpointId")
        if not self._has_matter_node(props):
            return lambda cluster, attribute: None

        def lookup(cluster, attribute):
            try:
                return self.device_sync.setting_limits(
                    int(node_id), int(endpoint_id), cluster, attribute)
            except Exception as exc:  # pylint: disable=broad-except
                # a broken lookup hides the field, never breaks the dialog
                self.logger.debug("setting-limits lookup failed for node %s/%s: %s",
                                  node_id, endpoint_id, exc)
                return None

        return lookup

    def _setting_attribute_list_lookup(self, props):
        """A ``cluster -> AttributeList`` lookup for one device.

        The capability half of offering a setting: the device's own statement
        of which attributes it implements. Separate from the limits lookup
        because most settings take their bounds from the spec, so "are the
        limits readable?" cannot answer "does this unit have the attribute?".
        """
        node_id = props.get("nodeId")
        endpoint_id = props.get("endpointId")
        if not self._has_matter_node(props):
            return lambda cluster: None

        def lookup(cluster):
            try:
                return self.device_sync.attribute_list(int(node_id), int(endpoint_id), cluster)
            except Exception as exc:  # pylint: disable=broad-except
                # unknown, never "absent"
                self.logger.debug("attribute-list lookup failed for node %s/%s: %s",
                                  node_id, endpoint_id, exc)
                return None

        return lookup

    def _save_removed_state_log(self, blob: str) -> None:
        """Persist ``removed_state_log`` (issue #312).

        Same discipline as ``DiagnosticsMenuMixin._save_survey_log``: written
        through ``self.pluginPrefs`` at call time rather than a captured
        mapping, because Indigo rebinds it when the PluginConfig dialog is
        saved, and committed via ``savePluginPrefs`` without which it survives
        only until the plugin stops.

        Caught and logged rather than left to escape into
        ``RemovedStateLog._persist``, which is deliberately silent for the same
        reason ``SurveyLog._persist`` is (issue #308: the caller supplies the
        save hook and logs there). A failure here is minor — the affected
        device(s) reprint their removed-state INFO once more on the next
        rebuild and, since issue #402, may re-create a state removed last run
        (moving ``lastSuccessfulComm``) at the next restart — which is why
        WARNING rather than anything louder.
        """
        try:
            self.pluginPrefs[REMOVED_STATE_LOG_PREF] = blob
            indigo.server.savePluginPrefs()
        except Exception as exc:  # pylint: disable=broad-except
            # bookkeeping must never sink a device rebuild
            self.logger.warning(
                "Matter: could not save the removed-state log (%s) — the affected "
                "device(s) will reprint their state-removal notice on the next rebuild and may "
                "re-create a removed state at the next restart.", exc)

    def getDeviceStateList(self, dev):  # noqa: N802
        """Build this device's states from what the DEVICE says it implements.

        Devices.xml declares a setting's state for a whole device *type*, so
        Indigo creates it on every unit of that type and initialises it to 0
        (issue #190). For a unit that does not implement the attribute, that 0 is
        Indigo's default and means nothing — but it is indistinguishable from a
        real reading, and for StartUpOnOff it is even a *valid* value ("Off"), so
        it reads as genuine configuration. A state is visible to triggers,
        control pages and the API, so someone can build a trigger on a setting
        the device has no concept of and watch it never fire.

        The device's own AttributeList is the authority; a reading never is.
        Unlike ConfigUI fields — static XML per type, no runtime injection —
        states CAN be built per device, which is what this does.

        Four rules, all load-bearing:

        * The parent's list is Indigo's live internal cache for the type, not a
          copy. Returning a filtered ``indigo.List`` leaves it untouched;
          mutating it in place would corrupt every later call and eventually the
          XML serialiser.
        * Only a positive NO removes a state — see
          ``device_settings.unimplemented_states``. Unknown keeps it.
        * While a setting's answer is unknown, a state this device does not
          currently hold and that a positive NO removed last time (the persisted
          ``removed_state_log``) is not re-created (issue #402). Otherwise a unit
          that lacks the attribute would gain the state at every start (cold
          cache), then lose it again at the first reconcile, and the write that
          follows the re-declare moves ``lastSuccessfulComm``. This never
          withdraws a state the device holds; the first reconcile settles the
          answer from real evidence. Once every answer is known and nothing is
          removed the device's log entry is dropped: carrying already requires
          the device not to hold the state, so a stale entry could suppress a
          state for at most one cold-start window, and dropping it is housekeeping.
        * Anything unexpected keeps the whole list. A device that fails to build
          its states is far worse than a spurious 0.
        """
        states = super().getDeviceStateList(dev)
        try:
            # ONE read for both answers: the cache is lock-free, and two reads
            # could straddle a reconcile and disagree.
            absent, unknown = device_settings.classify_states(
                dev.deviceTypeId,
                self._setting_attribute_list_lookup(dict(dev.pluginProps)))
        except Exception as exc:  # pylint: disable=broad-except
            # never break a device's state list
            # .exception, not .debug: nothing expected can reach here. The gate
            # is a comprehension over a module constant plus `implements`, which
            # is total, and the attribute-list lookup swallows its own failures.
            # So this only ever fires on a programming error — and because it
            # fails open, the sole symptom would be #190 quietly not working.
            self.logger.exception(exc)
            return states
        if not absent and not unknown:
            self._forget_stale_removals(dev)
        carried = self._carried_over_removals(dev, unknown)
        if (not absent and not carried) or states is None:
            return states
        drop = {setting.key: setting for setting in absent}
        kept = indigo.List()
        removed = []
        unreadable = 0
        for state in states:
            try:
                key = state["Key"]
            except Exception:  # pylint: disable=broad-except
                # an entry we cannot read is an entry we keep
                unreadable += 1
                kept.append(state)
                continue
            if key in drop:
                removed.append(key)
            elif key in carried:
                continue
            else:
                kept.append(state)
        if unreadable:
            # Entry shape is uniform, so this is all-or-nothing in practice: if
            # one entry is unreadable the whole list is, nothing is ever removed,
            # and #190 silently does nothing on every device. Worth a line —
            # "Key" is not actually documented in the SDK reference, so a future
            # Indigo could rename it and this is the only warning anyone gets.
            self.logger.warning(
                'device "%s": %d of %d state entries could not be read, so the Matter '
                "capability filter was not applied to them", dev.name, unreadable, len(states))
        if removed:
            # Logged once per distinct ANSWER, not once per evaluation (issue
            # #312). The filtering above is correct to re-run on every rebuild
            # — Indigo calls this as a filter each time, and the cache the
            # answer is drawn from can have changed — but reprinting the same
            # removed-set on every rebuild was pure noise: ~3 lines/device on
            # every plugin start, forever, for an answer that essentially never
            # changes within a session. removed_state_log persists a
            # fingerprint per device so a genuinely NEW or CHANGED answer still
            # logs (including the very first time) while an unchanged repeat
            # does not. `None` (not wired — only possible if getDeviceStateList
            # runs before startup finishes) fails open to the old behaviour
            # rather than silently going quiet.
            #
            # A carried-over key (issue #402) is not part of this answer: it is
            # not named in the line. It IS part of what is recorded, so the next
            # cold start carries it again.
            log = getattr(self, "removed_state_log", None)
            fingerprint = device_settings.RemovedStateLog.fingerprint(removed + list(carried))
            if log is None or log.should_log(dev.id, fingerprint):
                # INFO, and worth it: a state disappearing silently breaks any
                # trigger or control page bound to it, with nothing in the log to
                # connect the two. One line per device rather than per state.
                #
                # Frequency: NOT at device start — deviceStartComm forces a rebuild
                # before the first reconcile has run, so the cache is cold, every
                # answer is unknown and nothing is removed (a state an earlier
                # positive NO withdrew is merely not re-created, silently). The
                # line comes from the first _refresh_state_lists after that
                # reconcile, and thereafter
                # when a node's AttributeLists change OR the pass created a device
                # (the refresh covers the whole node, so a new sibling reprints this
                # for the devices already filtered). Indigo also rebuilds when an
                # Edit Device dialog is dismissed, so editing one reprints it.
                self.logger.info(
                    'device "%s": removed the state(s) %s — this unit\'s AttributeList says it '
                    "does not implement %s, so the values shown were Indigo's defaults rather "
                    "than anything the device reported",
                    dev.name, ", ".join(f'"{key}"' for key in removed),
                    ", ".join(f"0x{drop[key].attribute:04X}" for key in removed))
                if log is not None:
                    log.record(dev.id, fingerprint)
        return kept

    def _carried_over_removals(self, dev, unknown) -> dict:
        """States to keep declining while their answer is unknown (issue #402).

        A state qualifies only if (a) its setting's answer is unknown, (b) the
        persisted ``removed_state_log`` says a positive NO removed it last time,
        and (c) the device does not currently hold it. (c) is what keeps ADR-0003
        literal: a state the device holds is never withdrawn on unknown.

        Fails open: no log, a raising lookup or unreadable ``dev.states`` all
        mean "carry nothing", i.e. the state is kept, as before.
        """
        if not unknown:
            return {}
        try:
            log = getattr(self, "removed_state_log", None)
            if log is None:
                return {}
            previous = log.last_removed(dev.id)
            if not previous:
                return {}
            held = dev.states
            return {setting.key: setting for setting in unknown
                    if setting.key in previous and setting.key not in held}
        except Exception as exc:  # pylint: disable=broad-except
            # fail open: keep the state
            self.logger.debug("could not consult the removed-state log for device %s: %s",
                              getattr(dev, "id", "?"), exc)
            return {}

    def _forget_stale_removals(self, dev) -> None:
        """Every answer is known and nothing is removed: drop the device's entry (#402).

        Housekeeping. Carrying requires the device not to hold the state, so a
        stale entry (a unit that later gains the attribute, e.g. a firmware
        update) could suppress a state for at most one cold-start window; this
        keeps the entry from outliving its evidence.
        """
        try:
            log = getattr(self, "removed_state_log", None)
            if log is not None:
                log.forget(dev.id)
        except Exception as exc:  # pylint: disable=broad-except
            # bookkeeping must never sink a device rebuild
            self.logger.debug("could not forget the removed-state entry for device %s: %s",
                              getattr(dev, "id", "?"), exc)

    def getDeviceConfigUiValues(self, pluginProps, typeId, devId):  # noqa: N802
        """Seed the Edit Device dialog with this device's CURRENT settings.

        Runs every time the dialog opens, and re-seeds from the device's Indigo
        states rather than from saved props — the device is the source of truth
        for a setting, not Indigo. That is what keeps the dialog honest when the
        value was last changed from another ecosystem (these devices are
        typically multi-admin), and it is why a write that fails does not leave
        a prop quietly disagreeing with the device forever.

        No live Matter read happens here: this is the Indigo UI thread, and a
        read from a sleepy device is seconds. See the device_settings docstring.
        """
        values = dict(pluginProps)
        # A brand-new device (devId 0) or one deleted mid-dialog has no states
        # and no node, so device_known below is False and the section is hidden.
        # That is an explicit gate, not an emergent one — spec-bounded settings
        # resolve with no device at all and used to be offered regardless.
        _prune_unoffered_failures(self, devId, typeId, values)
        states = self._device_states(devId)
        try:
            values.update(device_settings.config_ui_values(
                typeId, states, self._setting_limits_lookup(values),
                attribute_list=self._setting_attribute_list_lookup(values),
                device_known=self._has_matter_node(values),
                on_skip=self._log_setting_skips(devId),
                primed=self._setting_primed_lookup(devId)))
            # What this dialog was SEEDED with, remembered until it closes: a field
            # equal to its seed is "untouched" even if the device's value moves while
            # the dialog is open (another app), so an untouched Save never overwrites it.
            # Logical values: a Mode-bearing setting's (mode, text) folded into the one
            # string every comparison sees (#441).
            _remember_seed(self, devId, device_settings.seed_values(typeId, values))
            failure = str(states.get("settingsError") or "")
            values["settingsErrorShown"] = "yes" if failure else "no"
            values["settingsErrorText"] = failure
            values["settingsStale"] = "no"
            if values.get("hasAnySetting") == "yes":
                if not _matter_connected(self):
                    values["settingsStale"] = "server"
                elif _is_flagged_unreachable(devId, self.logger):
                    values["settingsStale"] = "device"
            if typeId == "matterNode":
                # Display-only summary of settings_report's SurveyLog for THIS
                # node (issue #204): the store stays in pluginPrefs (see
                # settings_report.SurveyLog's docstring for why), but its answer
                # now has somewhere to be read back besides the event log.
                # INSIDE this try, not after it: an uncaught exception here
                # would escape getDeviceConfigUiValues entirely, skip the
                # indigo.Dict(...) return below, and hit the C++ bridge with
                # nothing at all — the #186 failure mode the comment on that
                # return already documents.
                values["lastSurveySummary"] = self._survey_summary_for(values)
        except Exception as exc:  # pylint: disable=broad-except
            # never block the dialog over the settings section
            self.logger.exception("could not build device settings for %s: %s", devId, exc)
            # ...and never leave an old saved value in a field an untouched Save could
            # write: blank every setting field, hide the section, forget the seed.
            for setting in settings_for_type(typeId):
                values[setting.key] = ""
                if setting.has_mode:
                    values[device_settings.mode_field(setting)] = device_settings.MODE_UNREAD
                values[device_settings.marker_field(setting)] = device_settings.MARKER_NO
            values["hasAnySetting"] = device_settings.MARKER_NO
            values["settingsStale"] = "no"
            values["settingsErrorShown"] = "no"
            values["settingsErrorText"] = ""
            vars(self).get("_dialog_seeds", {}).pop(devId, None)
        # MUST be indigo.Dict, not a plain dict — the same shape
        # getPrefsConfigUiValues returns. Returning a plain dict fails INSIDE
        # Indigo's C++ bridge, which logs
        #   Error in plugin execution UiGetValues2: No registered converter was
        #   able to extract a C++ reference to type CXmlDict from this Python
        #   object of type dict
        # and then seeds NOTHING. For a section gated on hidden marker fields
        # that reads as "the feature is missing": the markers keep their
        # Devices.xml defaultValue of "no" and every field stays invisible, with
        # the only clue an error naming an internal symbol rather than this
        # method. Cost an hour on jarvis (#186); the tuple type is load-bearing.
        return (indigo.Dict(values), indigo.Dict())

    # Indigo 2025.2's PluginBase carries snake_case aliases for these callbacks
    # alongside the camelCase names and does not document which it dispatches
    # on — the same hedge getPrefsConfigUiValues above already makes. On this
    # build the camelCase names ARE the ones called (proven by the UiGetValues2
    # error above arriving at all), so these are belt-and-braces against a
    # future build preferring the other spelling, not a fix for anything
    # observed.
    def get_device_config_ui_values(self, pluginProps, typeId, devId):
        return self.getDeviceConfigUiValues(pluginProps, typeId, devId)

    def validate_device_config_ui(self, valuesDict, typeId, devId):
        return self.validateDeviceConfigUi(valuesDict, typeId, devId)

    def closed_device_config_ui(self, valuesDict, userCancelled, typeId, devId):
        return self.closedDeviceConfigUi(valuesDict, userCancelled, typeId, devId)

    def getSettingOptions(self, filter="", valuesDict=None, typeId="", targetId=0):  # noqa: N802, A002
        """Picker rows for ANY menu-rendered setting in the Edit Device dialog.

        One callback for every such field: Indigo tells a list method which
        field asked via the ``<List filter="…">`` attribute, so the filter
        carries the setting key and this does not need a method per setting.

        Distinct from :meth:`getSensitivityLevels` (the issue #85 ACTION's
        picker) because the two degrade differently, and deliberately so. The
        action's list must always offer something — it is building an automation
        that may run long before the device is ever reachable. This one is
        backed by the same bounds that gate the field's visibility, and while the
        device's value has not been read it leads with a "not read yet (leave
        unchanged)" row, so the field is never hidden and never guesses.
        """
        props = dict(valuesDict or {})
        try:
            dev = indigo.devices[targetId]
            props.setdefault("nodeId", dev.pluginProps.get("nodeId"))
            props.setdefault("endpointId", dev.pluginProps.get("endpointId"))
        except Exception as exc:  # pylint: disable=broad-except
            # fall back to whatever the dialog carries
            self.logger.debug("getSettingOptions: no device %r: %s", targetId, exc)
        wanted = str(filter or "").strip()
        for offer in device_settings.offered_settings(
                typeId, self._setting_limits_lookup(props),
                self._setting_attribute_list_lookup(props),
                self._has_matter_node(props)):
            if offer.setting.has_mode and wanted == device_settings.mode_field(offer.setting):
                # The Mode menu of a numeric setting whose null can be chosen (#441).
                return device_settings.mode_rows(
                    offer, self._setting_primed_lookup(targetId),
                    current=(valuesDict or {}).get(wanted),
                    unread_label=self._setting_unread_label_lookup(targetId))
            if wanted and offer.setting.key != wanted:
                continue
            rows = device_settings.picker_rows(
                offer, self._setting_primed_lookup(targetId),
                current=(valuesDict or {}).get(offer.setting.key),
                state=self._device_states(targetId).get(offer.setting.key),
                unread_label=self._setting_unread_label_lookup(targetId))
            if rows is not None:
                return rows
        return []

    def closedDeviceConfigUi(self, valuesDict, userCancelled, typeId, devId):  # noqa: N802
        """Apply any CHANGED device settings after the dialog closes.

        The write lives here rather than in validation for one reason: a write
        and its read-back against a sleepy Thread device take seconds, and doing
        that inside validateDeviceConfigUi would freeze the Indigo UI with no
        way out. By the time this runs the dialog is gone, so the round trip
        goes onto the asyncio loop and reports through the event log and the
        device's ``settingsError`` state instead of a dialog (never the device error
        flag, which means "unreachable" and nothing else).

        The consequence worth knowing: a failure surfaces AFTER the dialog has
        closed. It is logged as an error, recorded in ``settingsError`` (shown when the
        dialog next opens), and because the dialog re-seeds from device state on every
        open, reopening it shows what the device actually holds — never the value that
        failed.
        """
        # The remembered seed is spent either way (Save or Cancel).
        slot = vars(self).get("_dialog_seeds", {}).pop(devId, None)
        seeds = None if slot is None or slot["ambiguous"] else slot["seeds"]
        superseded = [] if slot is None else slot.get("superseded", [])
        if userCancelled or not settings_for_type(typeId):
            return
        if seeds is None:
            # Nothing can be called an edit without the values the dialog started
            # with: planning against the device's state or saved props could write a
            # value the user never chose. Say so only if a setting field has content.
            if device_settings.candidate_edits(
                    typeId, valuesDict, self._setting_limits_lookup(valuesDict),
                    self._setting_attribute_list_lookup(valuesDict),
                    self._has_matter_node(valuesDict), self._device_states(devId)):
                self.logger.warning(
                    "%s: the dialog's starting values were not available (it was reopened "
                    "or the plugin restarted), so no setting was written - please reopen the dialog "
                    "and change the setting again", _device_log_name(devId))
            return
        try:
            plans = device_settings.planned_writes(
                typeId, valuesDict, self._device_states(devId),
                self._setting_limits_lookup(valuesDict),
                self._setting_attribute_list_lookup(valuesDict),
                self._has_matter_node(valuesDict),
                primed=self._setting_primed_lookup(devId), seeds=seeds)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: anything planned_writes() raises while working out what the
            # dialog changed. Safe because it aborts having submitted NOTHING, which is
            # the only correct direction for a write path: an unknown plan must never
            # become a burst of writes to a possibly battery-powered device (the
            # failure _device_states' docstring describes). No test drives this arm
            # (#310 audit).
            self.logger.exception("%s: could not work out device setting changes: %s",
                                  _device_log_name(devId), exc)
            return
        plans = _drop_superseded(self, devId, valuesDict, plans, superseded)
        if not plans:
            return
        if self.runtime is None or not _matter_connected(self):
            # Refused up front: a write that can only fail would also replace the
            # device's "unreachable" flag with "setting failed". (Validation refuses
            # an unsendable edit first; this is the backstop.)
            self.logger.error(
                "%s: cannot apply device settings (%s) — the plugin is NOT connected to "
                "matter-server (the Matter connection is not running); nothing was written",
                _device_log_name(devId), ", ".join(plan.setting.label for plan in plans))
            return
        if not self._has_matter_node(valuesDict):
            # Belt-and-braces: planned_writes is already gated on the same
            # check, so reaching here means the two disagree. int() on an
            # absent node id would throw a raw traceback out of a dialog-close
            # callback, with no user-facing message and the remaining plans
            # abandoned.
            self.logger.error(
                "%s: cannot apply device settings — it has no Matter node yet", _device_log_name(devId))
            return
        node_id = int(valuesDict.get("nodeId"))
        endpoint_id = int(valuesDict.get("endpointId"))
        for plan in plans:
            _submit_setting_write(self, node_id, endpoint_id, int(devId), plan)

    def _device_states(self, dev_id) -> dict:
        """This device's states, or {} if it has none we can read.

        {} is not harmless: planned_writes compares against it to decide what
        CHANGED, so an empty mapping makes every offered setting look changed
        and turns a dialog opened to read values into a burst of writes to a
        possibly battery-powered device. Narrow catch and a log line, so that
        outcome is never silent — KeyError is the one anticipated case (a
        brand-new devId 0, or a device deleted mid-dialog).
        """
        try:
            return dict(indigo.devices[dev_id].states)
        except KeyError:
            self.logger.debug("device %s has no states (new or deleted mid-dialog)", dev_id)
            return {}
        except Exception as exc:  # pylint: disable=broad-except
            # unexpected, and it changes what we write
            self.logger.warning(
                "could not read states for device %s (%s) — every setting will look "
                "changed, so only settings you actually edited should be saved", dev_id, exc)
            return {}

    async def _apply_setting(self, node_id, endpoint_id, dev_id, plan) -> None:
        """Loop-side half of a settings write: send, verify, report.

        Runs on the asyncio loop, so the STATE write goes through
        ``device_sync.apply_states`` — the same discipline the attribute
        firehose and the export bridge's command dispatch already use. The device
        error flag is NEVER set here: it means "unreachable" and nothing else, so a
        failure is recorded on the ``settingsError`` state instead.
        """
        label = plan.setting.label
        observed: list = []
        cause: list = []
        who = _device_log_name(dev_id)
        try:
            # The device's own resolved bounds name a picker's options in the log line
            # ("High (most sensitive)", not "2"); unknown bounds fall back to the number.
            bounds = plan.setting.resolve_bounds(
                lambda cluster, attribute: self.device_sync.setting_limits(
                    node_id, endpoint_id, cluster, attribute))
        except Exception:  # pylint: disable=broad-except
            # a display nicety: never stops the write
            self.logger.debug("%s: could not resolve bounds for %s's log text", who, label,
                              exc_info=True)
            bounds = None
        try:
            ok, message = await device_settings.apply_setting(
                self.matter, node_id, endpoint_id, plan,
                on_observed=observed.append, on_cause=cause.append, bounds=bounds)
        except Exception as exc:  # pylint: disable=broad-except
            # a crash here must not kill the loop
            self.logger.exception('%s: "%s" could not be applied: %s', who, label, exc)
            # The user asked for a change and nothing says it did not happen: record it,
            # and since we do not know what the device holds, the setting is unread again.
            try:
                self.device_sync.mark_setting_unread(dev_id, plan.setting.key)
            except Exception as inner:  # pylint: disable=broad-except
                # bookkeeping after a crash must not itself escape
                self.logger.warning("%s: could not mark %s unread (%s)", who, label, inner)
            _record_setting_outcome(self, dev_id, plan, "the write failed unexpectedly, see the event log")
            return
        if ok:
            self.logger.info("%s: %s", who, message)
            # The read-back already proved this value is on the device, so this
            # is a confirmed write-through, not the optimistic echo the #85
            # action does. apply_states also clears any stale error flag.
            try:
                # state_entry, so a confirmed null carries its display text ("previous ...").
                self.device_sync.apply_states(dev_id, [plan.setting.state_entry(plan.value)])
            except Exception as exc:  # pylint: disable=broad-except
                # The write succeeded on the DEVICE. apply_states can raise after the state
                # was written and primed (e.g. clearing the error flag at its end), so ask
                # what Indigo's state holds now rather than assuming (#392).
                if _shown_setting_value(dev_id, plan.setting.key) == plan.value:
                    self.logger.error(
                        '%s: "%s" took the value on the device and Indigo\'s state shows it, but a '
                        "later step of the state update failed (%s); the setting was not marked as "
                        "not read", who, label, exc)
                else:
                    # Subscriptions report on change, so a value that already matches may
                    # never be reported again: the state is NOT promised to correct itself.
                    # Mark the setting unread so it is shown as not read (the dialog will not
                    # offer the old value as current) until the device next reports it
                    # (ADR-0020).
                    self.logger.error(
                        '%s: "%s" took the value on the device, but Indigo\'s state could not be '
                        "updated (%s); the setting is shown as not read (the dialog will not offer the "
                        "old value as current) until the device next reports it, for example after a "
                        "reconnect or a plugin restart", who, label, exc)
                    try:
                        self.device_sync.mark_setting_unread(dev_id, plan.setting.key)
                    except Exception as inner:  # pylint: disable=broad-except
                        # bookkeeping after a failed state write must not itself escape
                        self.logger.warning("%s: could not mark %s unread (%s)", who, label, inner)
            # the device holds the value, so an older failure sentence is out of date
            _record_setting_outcome(self, dev_id, plan, None)
            return
        self.logger.error("%s: %s", who, message)
        # The device error flag is for REACHABILITY ONLY: a failed setting write never sets
        # (or replaces) it. The failure is recorded on the setting's own settingsError state.
        try:
            # A mismatch means the read-back told us what the device ACTUALLY
            # holds. Recording it keeps the dialog honest on next open — it
            # re-seeds from state, so leaving the stale value would show the
            # user a setting the device never adopted, which is the divergence
            # this whole feature exists to prevent.
            # observed == [None] is a read-back of NULL — a real answer for a
            # setting that declares a null state, so that is what is recorded
            # (neither the stale value nor the one asked for).
            actual = observed[0] if observed else None
            if actual is not None or (observed and plan.setting.null_state is not None):
                # Written without clearing the error: whatever flag the device has
                # (reachability) is not ours to clear.
                self.device_sync.apply_states(
                    dev_id, [plan.setting.state_entry(actual)], clear_error=False)
            else:
                # No answer at all, or a null for a setting with no null state: the state
                # still holds the old value and nothing confirms it, so it is unread again.
                self.device_sync.mark_setting_unread(dev_id, plan.setting.key)
        except Exception as exc:  # pylint: disable=broad-except
            # (A genuinely deleted device is handled inside the state writers; a KeyError
            # reaching here is a bug and must not skip recording the failure.)
            # The state write failed, so
            # the dialog will re-seed from state and show a setting the device
            # never adopted. The write failure was already reported
            # to the user at ERROR; this says the record of it did not stick.
            self.logger.warning(
                "%s: the setting failure could not be recorded (%s) — the device's "
                "settings dialog may show a value the device never adopted", who, exc)
        _record_setting_outcome(self, dev_id, plan, cause[0] if cause else "the write failed")

    def _server_is_managed(self) -> bool:
        """Does this plugin run matter-server itself? (``server_process`` None = it
        does not: LaunchAgent management is off.) Asked at failure time, not at
        construction, so switching management off later is honoured."""
        return self.server_process is not None

    def _build_commission_jobs(self):
        """The commissioning job table, wired to this plugin's own collaborators."""
        return CommissionJobs(
            self.matter, self.device_sync.create_from_raw, self.logger,
            schedule=self.runtime.submit,
            knows_node=self.device_sync.knows_node,
            managed=self._server_is_managed,
        )

    def deviceStartComm(self, dev):  # noqa: N802
        # Indigo builds a device's state list at creation and does NOT re-read
        # Devices.xml on plugin upgrade — without this refresh, states added in
        # a new release (e.g. colorCapabilities, issue #60) never exist on
        # fielded devices and every update logs an Indigo error.
        try:
            dev.stateListOrDisplayStateIdChanged()
        except Exception as exc:  # pylint: disable=broad-except
            # refresh failure must not block startComm
            # WARNING, not debug (issue #288 review finding E): since #288 a
            # failure here can mean twelve of matterBridgeHealth's fourteen states
            # are missing — Indigo silently discards a write to an undeclared
            # key, so the shared `_write_health_state` call stalls (including
            # `subscriptionHealth` itself) until the device is next restarted
            # cleanly. That is not a fact a user should only learn from a
            # debug log they were not tailing.
            self.logger.warning(
                "could not refresh device %s's state list (%s) — any states added by a "
                "plugin upgrade will be missing until this device restarts cleanly", dev.id, exc)
        # Backstop for type edits made while the plugin was not running (the
        # validateDeviceConfigUi guard can't fire then) — issue #58.
        created = dev.pluginProps.get("createdTypeId", "")
        if created and dev.deviceTypeId != created:
            self.logger.warning(
                "device %s (%s) was created as type %s but is now %s — Matter "
                "device types cannot be changed; delete the device and reload "
                "this plugin to recreate it correctly",
                dev.id, dev.name, created, dev.deviceTypeId,
            )
        self.device_sync.note_device(dev)
        self.device_sync.set_active(dev.id, True)
        # The state list was refreshed above, so any setting state a release
        # introduced exists now - but a reconcile may already have tried to prime it
        # and been dropped by the handler's "state exists?" guard. Re-prime from the
        # cached readings, then show "unknown" for whatever is still unread (Indigo's
        # bare 0 would look like a value; ADR-0007's uiValue convention). At plugin
        # start the "unknown" is DEFERRED (#405): flag_unread_settings only records the
        # device until the first reconcile has completed (or a wait has passed with none),
        # because writing it first and the snapshot value back after is two writes, each
        # moving lastSuccessfulComm, on an unreachable device. A cosmetic,
        # self-healing step: it must never stop a device starting.
        try:
            self.device_sync.reprime_settings(dev)
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.warning(
                "could not re-prime the setting states of device %s (%s)", dev.id, exc,
                exc_info=True)
        try:
            self.device_sync.flag_unread_settings(dev)
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.warning(
                "could not flag the unread setting states of device %s (%s)", dev.id, exc,
                exc_info=True)
        if dev.deviceTypeId == "matterRelay":
            self._prime_retired_on_time_state(dev)
        if dev.deviceTypeId == "matterNode":
            self._prime_absent_node_energy_state(dev)

    def _prime_absent_node_energy_state(self, dev) -> None:
        """Flag a node device's energy states as meterless — unless real
        evidence has already landed (issue #204 review, fix E; ADR-0007's
        flagged-state rule; hardened by the #204 verifier's evidence-checked-
        prime finding).

        Every ``matterNode`` device declares ``curEnergyLevel``/
        ``accumEnergyTotal`` unconditionally (Devices.xml — ep 0 may host an
        unlinkable 0x0090/0x0091 source with nowhere else to land, issue
        #204/ADR-0008), but MOST nodes have no energy measurement on endpoint
        0 at all. Left at Indigo's bare integer default, that reads as
        "0 W, plug off" — a PLAUSIBLE reading, exactly the #190 failure mode
        this plugin already knows to avoid, not "there is no meter here".
        ``uiValue`` fixes the DISPLAY the same way ``_prime_retired_on_time_state``
        does — but unlike that state, the ``value`` half here is NOT cosmetic:
        it is a real state write, visible to triggers and conditional logic
        exactly like any other. ``onTime``'s "invisible" claim does not
        transfer to this state: nothing ever writes ``onTime`` again once
        primed, so its flagged value can never diverge from reality. This
        state DOES get written again — by device_sync's own ``_prime_states``
        on every connect/reconnect — so a prime here is a live write that can
        race a genuine reading, not an inert label.

        ``deviceStartComm`` re-fires on EVERY prop change (nodeBaseName
        restamp, ``_reassert_capability_props``, any Edit-dialog Save — there
        is no ``didDeviceCommPropertyChange`` override to narrow it), not just
        first start. Priming unconditionally there clobbers a real ep-0
        reading mid-session with 0 — ``accumEnergyTotal`` especially, since it
        moves slowly enough that SQL Logger would log a huge negative delta
        immediately followed by an equally huge positive one once the real
        value returned. The guard below is what prevents that: before
        writing, read the device's CURRENT energy states directly off
        ``indigo.devices`` (the one place this method can see live state
        without a matter-server round trip). A real reading is on the device,
        and this method does nothing, when EITHER stored value (``curEnergyLevel``
        or ``accumEnergyTotal``) is not 0, or when either one's display text
        is something other than blank or the ``<no meter>`` placeholder — device_sync's
        own priming pass owns that value from here. The stored value is the evidence
        that survives (#417): no handler sends a display text for a real reading, and
        a reading that differs from the stored value removes the text, so blank text
        is NOT "no meter". The text check still covers "unknown" (#397): a reading
        marked unknown for a null belongs to a device that HAS a meter.

        Two limits, neither fixed here. (1) A node whose power AND energy both read
        exactly 0 looks like a fresh node, so it shows ``<no meter>`` after a plugin
        start or a settings save, and keeps it until the reading changes or the plugin
        next reconnects to matter-server (a subscription sends nothing while the value
        stays 0, and nothing orders the first reconcile after ``deviceStartComm``);
        each such start also moves the device's last-communication time. Not measured
        on a real device. When a real reading does arrive it replaces the placeholder
        (``DeviceSync._with_unknown_cleared``). (2) A node device that once held its
        own reading and whose meter later becomes linked to a child device (or
        disappears) keeps its last stored value, because this guard can no longer
        reset it (follow-up issue #420).

        Never raises: a cosmetic label must not be able to stop device start.
        A device absent from ``indigo.devices`` is primed (nothing to protect);
        any other failure to read the evidence is NOT primed and is warned about.
        """
        try:
            try:
                live = indigo.devices[dev.id]
            except KeyError:
                # The device is not in indigo.devices at all, so it cannot be
                # holding a real reading for the guard to protect — and if it is
                # genuinely gone the apply_states below lands on nothing. Falls
                # through to the prime deliberately: the state must not be left
                # at Indigo's plausible-looking bare 0 (#190) just because a
                # device was mid-creation when startComm ran. Pinned by
                # test_prime_absent_node_energy_state_primes_a_device_absent_from_indigo_devices.
                # ONLY this lookup's KeyError means "absent"; the evidence below is
                # evaluated outside this handler so a KeyError there cannot read as it.
                leave_alone = False
            else:
                held = live.states
                # A real reading carries NO display text (no handler sends a uiValue, and on
                # Indigo 2026.1 a reading that differs from the stored value removes the text),
                # so blank text is not "no meter". A stored value other than 0 on either state
                # is the evidence a meter exists (#417). Absent counts as 0; any other kind of
                # value (negative, None, odd types) counts as a reading, because priming is the
                # destructive half. Display text other than blank / the placeholder (e.g.
                # "unknown", #397) on EITHER state also means a meter.
                leave_alone = (
                    any(held.get(key, 0) != 0 for key in NODE_ENERGY_KEYS)
                    or any(str(held.get(f"{key}.ui", "")) not in ("", NO_METER_TEXT)
                           for key in NODE_ENERGY_KEYS))
        except Exception as exc:  # pylint: disable=broad-except
            # The lookup or the evidence could not be READ or EVALUATED, and that is not
            # "no such device": the device most likely still exists and may well be
            # holding a real reading, so do not prime.
            #
            # Priming is the destructive half of this method — the docstring
            # above records that an unguarded prime clobbers a real ep-0
            # reading mid-session, and that accumEnergyTotal in particular then
            # makes SQL Logger log a huge negative delta immediately followed
            # by an equally huge positive one. This guard is the only thing
            # standing between that and every deviceStartComm, and startComm
            # re-fires on EVERY prop change.
            #
            # Skipping a prime costs a bare "0" in the display until the next
            # deviceStartComm (or, for a metered node, the next reconcile).
            # Skipping the GUARD costs logged data that was real. The previous
            # handler collapsed both failures into one and chose priming for
            # both ("a failed read must not block priming"), which let a
            # transient read failure — precisely when the server is least
            # trustworthy and the device most likely still there — do the
            # damage the guard exists to prevent.
            self.logger.warning(
                "could not read or evaluate the current energy reading of device %s (%s) — not "
                "flagging it as meterless, because that could overwrite a real reading",
                dev.id, exc, exc_info=True)
            return
        if leave_alone:
            return  # a real reading (#417), or one shown "unknown" (#397), is on the device
        try:
            self.device_sync.apply_states(
                dev.id,
                [{"key": key, "value": 0, "uiValue": NO_METER_TEXT} for key in NODE_ENERGY_KEYS],
                # a placeholder is not evidence the node is reachable (issue #402)
                clear_error=False)
        except Exception as exc:  # pylint: disable=broad-except
            # cosmetic, must not break device start
            #
            # Absorbing: a refused state write is caught and logged at WARNING inside
            # _write_keeping_error (clear_error=False), so only a lookup or
            # bookkeeping failure reaches here. Safe —
            # and note this is the ONE half of this method that is genuinely
            # cosmetic. The guard above is not: its failure can destroy a real
            # reading, which is why it no longer swallows (2026.29.7). Here the
            # write has already been cleared as safe by that guard, so losing
            # it costs a bare 0 in the display until the next deviceStartComm
            # (or, for a metered node, the next reconcile's priming pass).
            self.logger.debug("could not flag absent node energy state for %s: %s", dev.id, exc)

    def _prime_retired_on_time_state(self, dev) -> None:
        """Flag the retired ``onTime`` state as dead, on every start (#197).

        The setting is gone for good, but the state stays — ADR-0006's
        Confirmation found that withdrawing a state leaves any trigger already
        bound to it silently orphaned, which is worse than keeping one that
        never moves (workspace ADR-0007). Nothing writes ``onTime`` any more
        (``on_off.py``'s ``SETTING_STATES`` no longer maps it), so without this
        it would just sit at whatever Indigo's own default is and look like a
        stalled reading rather than a dead field. ``uiValue`` fixes that: it is
        display-only (Indigo API v1.6+), invisible to triggers and conditional
        logic, so it cannot repeat the #190 "phantom zero" mistake — a user
        looking at the device's properties sees ``<unused>``, not ``0``.

        Called by ``deviceStartComm`` — runs after ``stateListOrDisplayStateIdChanged``,
        which is what puts ``onTime`` on the device's state list in the first
        place for units created before this state existed.

        Never raises: a cosmetic label must not be able to stop device start.
        """
        try:
            self.device_sync.apply_states(
                dev.id, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}],
                # a placeholder is not evidence the device is reachable, and once
                # it is in place this writes nothing (issue #402)
                clear_error=False)
        except Exception as exc:  # pylint: disable=broad-except
            # cosmetic, must not break device start
            #
            # Absorbing: a refused state write is caught and logged at WARNING inside
            # _write_keeping_error (clear_error=False), so only a lookup or
            # bookkeeping failure reaches here.
            self.logger.debug("could not flag retired onTime state for %s: %s", dev.id, exc)

    def deviceStopComm(self, dev):  # noqa: N802
        self.device_sync.set_active(dev.id, False)
        self.device_sync.discard_pending_unread_flag(dev.id)

    # ------------------------------------------------------------------
    # Device actions → Matter commands (bridged onto the loop, 5s ack)
    # ------------------------------------------------------------------
    def actionControlDevice(self, action, dev):  # noqa: N802
        _build_and_send(self, dev, action, "deviceAction")

    def actionControlThermostat(self, action, dev):  # noqa: N802
        # A thermostat's own status requests (the SDK thermostat example's list) are a node
        # refresh here, like the universal Request Status (issue #401).
        thermostat = indigo.kThermostatAction
        if action.thermostatAction in tuple(getattr(thermostat, n) for n in _THERMOSTAT_REQUEST_ACTIONS):
            self._refresh_node(dev)
            return
        _build_and_send(self, dev, action, "thermostatAction", "deviceAction")

    def _send_built_commands(self, commands, dev) -> None:
        """Send a handler's command(s). Handlers may return one MatterAction or
        a list for composite operations (the colour W slider is CT mode + level
        — two Matter commands); each is sent and acked individually so a
        failure surfaces on the device exactly as a single command's would. Every
        command is sent; but a later success may clear the flag an earlier failure set, so
        if any command failed and the last one succeeded the device is flagged again
        ("cmd failed" - the failure's own "timeout" is not kept) (issue #390).

        Callers handle "nothing to send" first (``_build_and_send`` logs it); ``commands`` is
        one command or a non-empty list."""
        if not isinstance(commands, list):
            commands = [commands]
        failed = False
        succeeded = True
        for command in commands:
            succeeded = self._send_matter_command(command, dev)
            failed = failed or not succeeded
        if failed and succeeded:
            dev.setErrorStateOnServer("cmd failed")

    def actionControlSensor(self, action, dev):  # noqa: N802
        self.logger.info('ignored "%s" — Matter sensor is read-only', dev.name)

    def actionControlUniversal(self, action, dev):  # noqa: N802
        """Indigo's universal buttons: Request Status / Update / Reset / Beep.

        Without this method Indigo logs "plugin does not define method
        actionControlUniversal" whenever a user presses the energy Update/Reset
        (or status) buttons. Request Status and Energy Update re-interview the
        node (see _refresh_node) to re-read its attributes incl. power/energy.
        Energy Reset is surfaced as unsupported: Matter's accumulated energy is
        cumulative on the device and there is no Matter command to zero it (and
        silently bouncing the Indigo state to 0 would be undone by the device's
        next report). Beep, and any other universal action not handled above, sends nothing and
        says so at info (Matter has Identify, but this plugin does not send it)."""
        universal = indigo.kUniversalAction
        cmd = action.deviceAction
        if cmd in (universal.RequestStatus, universal.EnergyUpdate):
            self._refresh_node(dev)
        elif cmd == universal.EnergyReset:
            self.logger.info(
                '"%s": Matter accumulated energy is cumulative on the device and '
                "cannot be reset from Indigo (no Matter command exists for it).", dev.name)
        else:
            # This plugin sends nothing for Beep (Beep is the one universal action Indigo offers
            # every device) or any universal action not handled above (issue #401)
            self.logger.info('"%s": %s is not supported by the Matter plugin; nothing was sent',
                             dev.name, _indigo_action_name(action, "deviceAction"))

    def getSensitivityLevels(self, filter="", valuesDict=None, typeId="", targetId=0):  # noqa: N802, A002, ARG002
        """List-callback populating the Set Sensitivity Level action's picker.

        Reads SupportedSensitivityLevels (0x0080/0x0001), cached by device_sync
        at the device's last create/reconcile pass — get_node's snapshot isn't
        otherwise retained (issue #85). A CONFIRMED count of 3 gets the Aqara
        FP300's real labels (Low/Standard/High); any other confirmed count gets
        generic "Level N" options. Unknown (device not yet reconciled, or
        offline) never presumes the FP300 labelling — it degrades to a generic
        0..2 scale so the dialog is never empty but also never lies about what
        the device actually supports.
        """
        known = None
        try:
            dev = indigo.devices[targetId]
            node_id = dev.pluginProps.get("nodeId")
            endpoint_id = dev.pluginProps.get("endpointId")
            if node_id and endpoint_id not in (None, ""):
                known = self.device_sync.sensitivity_levels_supported(int(node_id), int(endpoint_id))
        except Exception as exc:  # pylint: disable=broad-except
            # never break the dialog; degrade to the generic fallback
            self.logger.debug("getSensitivityLevels: could not resolve device %r: %s", targetId, exc)
        if known and known > 0:
            labels = ["Low (0)", "Standard (1)", "High (2)"] if known == 3 else [f"Level {i}" for i in range(known)]
        else:
            labels = [f"Level {i}" for i in range(3)]  # unconfirmed — generic 3-level fallback
        return [(str(i), label) for i, label in enumerate(labels)]

    def getCtCalibrationScope(self, filter="", valuesDict=None, typeId="", targetId=0):  # noqa: N802, A002, ARG002
        """List-callback for the Calibrate Colour-Temperature Bounds action's
        "Sweep:" field (issue #293's calibration extension): "all" plus one
        row per currently-exported CT-role device, so a person (or an
        automation calling executeAction) can target everything or one lamp.

        A device that fails to resolve costs its row, not the whole list —
        same discipline as ``ExportDialogMixin.getExportCandidates``'s own
        per-row try/except, just without that method's truncation/dedup
        machinery, because this list is bounded by the export allow-list,
        not by every Indigo device.
        """
        options = [(ALL_OPTION_ID, "All exported colour-temperature lights")]
        if self.exports is None:
            return options
        try:
            for entry in self.exports.all():
                if entry.role not in ct_bounds.CT_ROLES:
                    continue
                dev = self._indigo_device(entry.indigo_device_id)  # pylint: disable=no-member  # ExportDialogMixin (issue #146)
                name = str(getattr(dev, "name", "") or "") if dev is not None else \
                    f"(deleted device {entry.indigo_device_id})"
                options.append((str(entry.indigo_device_id), name))
        except Exception as exc:  # pylint: disable=broad-except
            # a broken picker must still offer "all"
            self.logger.debug("getCtCalibrationScope: could not list CT exports: %s", exc)
        return options

    def actionCalibrateCtBounds(self, action, dev=None, caller_waiting_for_result=None):  # noqa: N802
        """Issue #293's calibration action: parse the "Sweep:"/"Skip lamps
        that are currently on" props and hand off to
        ``CTCalibrationEngine.start``, which does the actual work on its own
        background thread — see ``ct_calibration.py``'s module docstring for
        why this callback must not do any of that work itself.

        Returns promptly whether or not ``callerWaitingForResult`` (an
        ``executeAction(..., waitUntilDone=True)`` caller) is set: Indigo's
        wait is satisfied by this method RETURNING, not by the sweep
        finishing, and there is nothing about this action worth a result
        value — its outcome is the log, exactly like
        ``actionShareMatterNode``.

        Props are read tolerantly (``action.props`` is an ``indigo.Dict``-
        like mapping, but a scripted ``executeAction`` call can hand either a
        ``str`` or an ``int`` for a device-id-shaped field) — ``scope`` is
        coerced through ``str`` before comparing to :data:`ALL_OPTION_ID` and
        through ``int`` before use as a device id, and either failure is
        reported here rather than left for the engine to discover, because
        the engine's own device-id filtering only ever silently DROPS an
        unparseable id (see ``CTCalibrationEngine.start``).
        """
        if self._ct_calibration is None:
            self.logger.error(
                "Calibrate Colour-Temperature Bounds: the export bridge has not started yet — "
                "try again once the plugin has finished starting.")
            return
        skip_lit = self._truthy(action.props.get("skipLit", True))  # pylint: disable=no-member  # ExportDialogMixin (issue #146)
        scope = str(action.props.get("scope", ALL_OPTION_ID) or ALL_OPTION_ID)
        device_ids = None
        if scope != ALL_OPTION_ID:
            try:
                device_ids = [int(scope)]
            except (TypeError, ValueError):
                self.logger.error(
                    "Calibrate Colour-Temperature Bounds: invalid device selection %r", scope)
                return
        self._ct_calibration.start(device_ids=device_ids, skip_lit=skip_lit)

    def actionSetSensitivityLevel(self, action, dev):  # noqa: N802
        """Custom device action (issue #85): write BooleanStateConfiguration's
        writable CurrentSensitivityLevel (0x0080/0x0000) — the Aqara FP300's
        motion sensitivity (co-located with OccupancySensing), or a contact
        sensor's equivalent per the Matter spec's own BooleanState pairing."""
        try:
            level = int(action.props.get("level", ""))
        except (TypeError, ValueError):
            self.logger.error('"%s": invalid sensitivity level %r', dev.name, action.props.get("level"))
            return
        if "sensitivityLevel" not in dev.states:
            # Defense-in-depth: the two Actions.xml entries are already scoped
            # to motion/contact types, but a stale saved action (or a future
            # filter change) could still hand us a device without the state.
            self.logger.error('"%s": device does not support sensitivity (no Boolean State '
                              'Configuration cluster)', dev.name)
            return
        node_id = dev.pluginProps.get("nodeId")
        endpoint_id = dev.pluginProps.get("endpointId")
        if not node_id or endpoint_id in (None, ""):
            self.logger.error('"%s": cannot set sensitivity — device has no Matter node/endpoint yet', dev.name)
            return
        supported = self.device_sync.sensitivity_levels_supported(int(node_id), int(endpoint_id))
        if supported and not 0 <= level < supported:
            self.logger.error(
                '"%s": sensitivity level %d out of range (device supports 0-%d)',
                dev.name, level, supported - 1,
            )
            return
        # Routed through the same verified write path the Edit Device dialog
        # uses (issue #186): ONE mechanism, two entry points. This action stays
        # because it serves a job the dialog cannot — changing a setting from an
        # automation — but it no longer echoes optimistically. A device that ACKs
        # and ignores would otherwise leave Indigo reporting a sensitivity the
        # device never adopted, which is precisely the bug #186 exists to kill.
        #
        # Fire-and-forget onto the loop rather than blocking: verification is a
        # second round trip to a device that may be asleep, and this runs on the
        # thread executing a trigger or action group.
        if self.runtime is None or self.matter is None:
            self.logger.error('"%s": cannot set sensitivity — the Matter connection '
                              'is not running', dev.name)
            return
        previous = None
        try:
            previous = int(dev.states.get("sensitivityLevel"))
        except (TypeError, ValueError):
            pass
        plan = device_settings.PlannedWrite(_SENSITIVITY_SETTING, level, previous)
        _submit_setting_write(self, int(node_id), int(endpoint_id), dev.id, plan)

    def actionReportNodeSettings(self, action, dev):  # noqa: N802, ARG002
        """Device-targeted twin of the "Report settable Matter settings…" menu
        item (issue #204): the same ``report_settable_attributes(force=True)``
        path ``DiagnosticsMenuMixin.menuReportSettings`` already uses, scoped
        to the one node ``dev`` (a matterNode) names — so an automation, not
        just a person at the menu, can ask what this node exposes that the
        plugin does not offer yet."""
        node_id = dev.pluginProps.get("nodeId")
        if not node_id:
            self.logger.error('"%s": cannot report settings — device has no Matter node id', dev.name)
            return
        try:
            node = self._fetch_node(int(node_id))
        except (TypeError, ValueError):
            self.logger.error('"%s": invalid Matter node id %r', dev.name, node_id)
            return
        except MatterUnavailable as exc:
            self.logger.warning('"%s": could not survey — %s', dev.name, exc)
            return
        if node is None:
            self.logger.warning(
                '"%s": could not survey — matter-server does not know this node', dev.name)
            return
        self.device_sync.report_settable_attributes(node, force=True)

    def actionShareMatterNode(self, action, dev):  # noqa: N802
        """Device-targeted twin of "Share a Matter device with another
        ecosystem…" (issue #210): the same ``_share_node`` core
        ``MatterServerMenuMixin.menuShareMatterNode`` uses, scoped to the one node
        ``dev`` (a matterNode) names — reachable from a control page,
        trigger, or action group, and the seam a future Domio "share this
        device" endpoint would call instead of the menu. There is no dialog
        here to report a refusal into, so the outcome only ever goes to the
        log — same shape as ``actionReportNodeSettings`` above.

        **``_share_node`` itself runs on a detached thread — unlike every
        other action in this file.** Indigo action callbacks share ONE queue
        with ``actionControlDevice``/``actionControlThermostat``/etc — the
        same queue a light switch's Toggle goes through. ``_share_node`` can
        block for up to ``SHARE_WINDOW_TIMEOUT`` (60s) waiting on
        matter-server, and unlike the modal menu item (which only blocks the
        Indigo UI thread the user pressing it is already staring at), this
        action is reachable from a trigger or schedule with nobody watching
        — a wedged matter-server would otherwise stall every OTHER action
        queued behind it, including turning off a light. Only ``_share_node``
        detaches: the node-id/duration validation above is synchronous,
        local, and fast (no I/O), so there is nothing to gain by threading it
        too, and doing so would only add a race to a plain validation error.
        """
        node_id = dev.pluginProps.get("nodeId")
        if not node_id:
            self.logger.error('"%s": cannot share — device has no Matter node id', dev.name)
            return
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            self.logger.error('"%s": invalid Matter node id %r', dev.name, node_id)
            return
        errors = indigo.Dict()
        # pylint: disable=no-member  # PairingMenuMixin._window_duration via MRO (issue #146)
        duration = self._window_duration(action.props, errors)
        # pylint: enable=no-member
        if duration is None:
            self.logger.error('"%s": cannot share — %s', dev.name,
                              errors.get("duration", "invalid duration"))
            return
        self.logger.debug('"%s": share starting on a detached thread (node %s, %ds window)',
                          dev.name, node_id, duration)
        threading.Thread(
            target=self._run_share_node, args=(dev.name, node_id, duration),
            name="matter-share", daemon=True,
        ).start()

    def _run_share_node(self, dev_name: str, node_id: int, duration: int) -> None:
        """The detached-thread body :meth:`actionShareMatterNode` starts.

        Extracted to its own method so a test can call it directly and
        deterministically instead of joining a real ``threading.Thread`` —
        everything it does (``runtime.submit``, ``self.logger``) is already
        safe to call from any thread, so there is nothing about running it
        inline in a test that changes its behaviour.
        """
        # pylint: disable-next=no-member  # MatterServerMenuMixin (issue #146)
        ok, message = self._share_node(node_id, duration)
        if not ok:
            self.logger.error('"%s": share failed — %s', dev_name, message)

    def _refresh_node(self, dev) -> None:
        """Re-interview the device's Matter node so matter-server re-reads its
        attributes; matter-server then emits a node_updated event which
        _refresh_live_node turns into refreshed Indigo states (incl. power/
        energy via the electrical handlers).

        NOTE: the interview ⇒ node_updated emission is matter-server behaviour,
        not guaranteed here — if it stops firing, a refresh becomes a no-op.
        Like _send_matter_command: visible error state on timeout/failure, cleared
        on success. A skip is a warning, as for a dropped command (issues #383, #401)."""
        if self.runtime is None or self.matter is None:
            self.logger.warning('Refresh of "%s" was not sent: the Matter connection is not started', dev.name)
            return
        node_id = dev.pluginProps.get("nodeId")
        if not node_id:
            self.logger.warning('Refresh of "%s" was not sent: the device has not been set up '
                                "against a Matter node yet", dev.name)
            return
        try:
            self.runtime.submit(self.matter.interview_node(int(node_id))).result(timeout=COMMAND_TIMEOUT)
            self.logger.info('refreshed "%s" (node %s)', dev.name, node_id)
            if getattr(dev, "errorState", ""):
                dev.setErrorStateOnServer("")  # refresh succeeded — clear a stale error
        except FuturesTimeoutError:
            self.logger.error('refresh of "%s" timed out', dev.name)
            dev.setErrorStateOnServer("timeout")
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: any non-timeout failure of interview_node — matter-server
            # down, node unreachable, or the node refusing. Safe because the user gets
            # an ERROR naming the device plus a visible errorState, and the two-value
            # vocabulary ("timeout" vs "cmd failed") is a deliberate UI contract pinned
            # by test_action_universal_refresh_timeout_logs_and_sets_error and its
            # failure twin.
            self.logger.error('refresh of "%s" failed: %s', dev.name, exc)
            dev.setErrorStateOnServer("cmd failed")

    _WRITE_ACCEPTED, _WRITE_REFUSED, _WRITE_UNRECOGNISED = (
        protocol.WRITE_ACCEPTED, protocol.WRITE_REFUSED, protocol.WRITE_UNRECOGNISED)

    @staticmethod
    def _action_label(action) -> str:
        """The action in a log line: ``write ep/cluster/attr`` or ``command Name (ep/cluster)``."""
        if isinstance(action, MatterWrite):
            return f"write {action.endpoint}/{action.cluster}/{action.attribute}"
        return f"command {action.command} ({action.endpoint}/{action.cluster})"

    @classmethod
    def _classify_write_result(cls, result):
        """Say what matter-server's answer to a write_attribute means (issue #395).

        The rules live in :func:`protocol.classify_write_result`, shared with the settings
        write path (issue #401); this is the plugin's seam for it."""
        return protocol.classify_write_result(result)

    def _write_outcome(self, action, dev, result) -> str:
        """Classify a write's answer and log it. A classifier bug is UNRECOGNISED, never a device failure."""
        try:
            outcome, detail = self._classify_write_result(result)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: a bug in our own classifier. It runs after the send has succeeded, so it
            # must not be reported as "Matter command to X failed" and flag a device that worked.
            self.logger.warning('Matter %s to "%s" was sent but its result could not be checked: %s',
                                self._action_label(action), dev.name, exc)
            return self._WRITE_UNRECOGNISED
        if outcome == self._WRITE_REFUSED:
            self.logger.error('Matter %s to "%s" was refused by the device: %s',
                              self._action_label(action), dev.name, detail)
        elif outcome == self._WRITE_UNRECOGNISED:
            shown = repr(result)
            if len(shown) > 200:
                shown = shown[:200] + "..."
            self.logger.warning('Matter %s to "%s": unrecognised result %s, so it is not known '
                                "whether the device accepted it", self._action_label(action), dev.name, shown)
        return outcome

    def _pin_hint(self, dev) -> str:
        """A leading space plus the PIN note when *dev* is a lock known to require a PIN, else "".

        Added to EVERY non-timeout failure for such a lock, whatever the actual error, so the
        note is worded as a standing fact, not the cause. Never raises: it only decorates a
        failure line, which must be logged whatever happens here (issue #389)."""
        try:
            if getattr(dev, "deviceTypeId", None) != "matterLock":
                return ""
            handler = self.registry.handler_for_device(dev)
            if handler is not None and handler.requires_pin(dev):
                return " " + PIN_FAILURE_NOTE
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: a lookup failure must not replace the real error line; the
            # worst outcome is the failure line without the extra explanation. The debug
            # call cannot raise: logging swallows handler errors and %s of an exception
            # is str(exc).
            self.logger.debug("PIN note lookup for %s failed: %s", getattr(dev, "name", "?"), exc)
        return ""

    def _send_matter_command(self, action, dev) -> bool:
        if self.runtime is None or self.matter is None:
            self.logger.warning('Command to "%s" was not sent: the Matter connection is not started', dev.name)
            return False
        # An action is either a cluster-command invoke or an attribute write.
        coro = self.matter.write(action) if isinstance(action, MatterWrite) else self.matter.send_command(action)
        label = self._action_label(action)
        try:
            result = self.runtime.submit(coro).result(timeout=COMMAND_TIMEOUT)
        except FuturesTimeoutError:
            self.logger.error("Matter command to %s (%s) timed out", dev.name, label)
            dev.setErrorStateOnServer("timeout")
            return False
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: any non-timeout failure of a Matter command — the server being
            # down, or the device rejecting the cluster command (a CT-only light sent
            # MoveToHueAndSaturation, the live case behind af8540b). Safe because both
            # are reported at ERROR with the device named and both leave a visible
            # errorState; a downed server also marks devices unreachable independently
            # via _on_disconnected, so the shared "cmd failed" state is short-lived.
            hint = self._pin_hint(dev)
            self.logger.error("Matter command to %s (%s) failed: %s%s", dev.name, label, exc, hint)
            dev.setErrorStateOnServer("cmd failed")
            return False
        # The send worked. What the device answered is judged OUTSIDE the try above, so a
        # fault in that judgement can never be reported as a failed command.
        if isinstance(action, MatterWrite):
            outcome = self._write_outcome(action, dev, result)
            if outcome == self._WRITE_REFUSED:
                dev.setErrorStateOnServer("cmd failed")
                return False
            if outcome == self._WRITE_UNRECOGNISED:
                return True  # may well have worked; keep any existing flag, set none
        if getattr(dev, "errorState", ""):
            dev.setErrorStateOnServer("")  # command succeeded — clear a stale error
        return True

    # ------------------------------------------------------------------
    # asyncio → Indigo event bridge (called on the loop thread)
    # ------------------------------------------------------------------
    def _on_matter_event(self, evt) -> None:
        # Stage isolation: a device_sync failure must not starve the job
        # reconcile below — reconcile_node_added can still recover the job
        # (it runs its own device-create pass), so it always gets its shot.
        try:
            self.device_sync.handle_event(evt)
        except Exception as exc:  # pylint: disable=broad-except
            # Absorbing: anything device_sync.handle_event() raises for one event.
            # This is STAGE ISOLATION, not loop survival — the loop is already
            # protected two layers up (matter_client._handle_event, then
            # ws_json_client._handle_frame, each with its own reason). Without it a
            # device_sync failure would starve jobs.reconcile_node_added below, which
            # can still recover the commission on its own device-create pass. Pinned
            # by test_device_sync_failure_does_not_starve_reconcile.
            self.logger.exception(exc)
        # A node that arrives AFTER its commission job timed out is matter-server
        # finishing the join in the background (issue #16): device_sync has just
        # created the devices (bare product name); now let the job table claim it,
        # apply suggestedName/suggestedRoom, and flip the job back to success so a
        # still-polling client gets the real outcome.
        if self.jobs is not None and evt.kind == protocol.EVT_NODE_ADDED:
            data = evt.raw.get("data") if evt.raw else None
            if isinstance(data, dict):
                self.jobs.reconcile_node_added(data)

    def _on_late_matter_response(self, late) -> None:
        # self.jobs is None only in the startup gap between MatterClient's
        # construction (which wires this hook) and CommissionJobs' own — that
        # gap never reaches the loop today (matter.run() is not scheduled
        # until both exist), but this guard costs nothing and keeps the
        # invariant honest rather than assumed, same as _on_matter_event above.
        if self.jobs is not None:
            self.jobs.note_late_response(late)
        # A single MatterClient fans every late response out to whichever of
        # its several possible senders' contexts matches (issue #210):
        # note_late_response above only claims a CommissionRequest and drops
        # anything else; this claims a ShareWindowRequest the same way. Both
        # run unconditionally — a late answer names at most one of them via
        # isinstance, never both, so there is no double-handling to guard.
        self._note_late_share_response(late)  # pylint: disable=no-member  # MatterServerMenuMixin (issue #146)

