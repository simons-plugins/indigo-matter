"""Cluster handler base classes.

Each Matter cluster (or composition of clusters on one endpoint) maps to an
Indigo device via a :class:`ClusterHandler`. This isolates Matter-spec knowledge
into one file per cluster so adding clusters later is a contained change.

``MatterCommand`` is imported from :mod:`protocol` (the single home for the
wire-level command shape); ``IndigoDeviceSpec`` describes an Indigo device to
create. This module is Indigo-free; concrete handlers import ``indigo`` only
where they translate Indigo actions.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from protocol import MatterCommand, MatterWrite  # re-exported for handlers/tests

__all__ = [
    "IndigoDeviceSpec", "MatterCommand", "MatterWrite", "ClusterHandler",
    "MatterAction", "ENDPOINT_OWNER_CLUSTERS", "base_props", "node_endpoint",
]

#: A handler action is either a cluster-command invoke or an attribute write.
MatterAction = Union[MatterCommand, MatterWrite]

#: Clusters whose handler owns the whole endpoint. When one of these is present,
#: OnOff/LevelControl on the same endpoint are subordinate controls of that
#: device (a fan's power switch, a thermostat's enable) and must NOT produce a
#: standalone relay/dimmer — that would duplicate the device in Indigo. The
#: Matter spec makes such combinations normal: e.g. the Fan device type
#: mandates OnOff alongside FanControl since Matter 1.2 (issue #58).
ENDPOINT_OWNER_CLUSTERS = frozenset({
    0x0081,  # ValveConfigurationAndControl
    0x0101,  # DoorLock
    0x0102,  # WindowCovering
    0x0201,  # Thermostat
    0x0202,  # FanControl
})


@dataclass
class IndigoDeviceSpec:
    """Description of an Indigo device to create for a Matter endpoint."""
    device_type_id: str
    name: str
    props: dict
    initial_states: dict = field(default_factory=dict)


def base_props(node: Any, endpoint: Any) -> dict:
    """The identity props every handler stamps on a newly created device.

    ``nodeId``/``endpointId`` are how device_sync and action dispatch find
    the Matter endpoint a device represents again later; ``vendorName``/
    ``productName`` are display-only, carried through from the node's
    interview. Every ``create_indigo_devices`` starts its ``props`` dict
    with exactly this shape before adding cluster-specific capability props.
    """
    return {
        "nodeId": str(node.node_id),
        "endpointId": str(endpoint.endpoint_id),
        "vendorName": node.vendor_name,
        "productName": node.product_name,
    }


def node_endpoint(indigo_dev: Any) -> tuple[int, int]:
    """(node_id, endpoint_id) an Indigo device represents, from its props.

    Every action-dispatch handler needs this pair to address the Matter
    command/write at the right node and endpoint; ``pluginProps`` is where
    :func:`base_props` put them at creation. Indigo-free like the rest of
    this module — it only reads ``pluginProps``, never touches ``indigo``.
    """
    node_id = int(indigo_dev.pluginProps["nodeId"])
    endpoint_id = int(indigo_dev.pluginProps["endpointId"])
    return node_id, endpoint_id


#: Devices already warned about this plugin run (issues #367, #384) — one warning
#: per device, not one per button press. Shared by every Toggle path that goes
#: through ``shown_on_state`` (on/off, lock, fan, valve). A device leaves the set
#: as soon as ``shown_on_state`` reads a usable bool for it (a real bool whose
#: ``onOffState`` is not displayed as "unknown", #397), so a later bad episode
#: warns again. Module-level because the helper has no access to DeviceSync;
#: keyed on the Indigo device id.
TOGGLE_FALLBACK_WARNED: set = set()


_MATTER_TOGGLE_OUTCOME = ("Matter Toggle was sent; the result follows the device's own state, "
                          "not what Indigo shows")


class NothingSentLogged(list):
    """What a handler returns when it sends NOTHING and has already told the user why.

    An empty list, so every existing consumer treats it as "no commands"; the plugin tells
    it apart from a bare ``None``/``[]`` (an action the device does not support, which the
    plugin must announce) so a press never produces two log lines (issue #401).
    """


def shown_on_state(indigo_dev: Any, outcome: str = _MATTER_TOGGLE_OUTCOME,
                   repeat_message: Optional[str] = None) -> Optional[bool]:
    """The on/off state Indigo SHOWS, or ``None`` when it is not a usable ``bool``.

    The one place that decides whether ``onState`` can be trusted for a Toggle
    (issues #367, #384): only a real ``bool`` counts. A missing state, ``None``,
    ``"false"`` or ``1`` must never be guessed at by truthiness, and a property
    that raises (including an AttributeError from inside it) is unusable too. So is a
    bool whose ``onOffState`` display text is "unknown" (#397, ADR-0022: the plugin has
    flagged it as no longer reported), and so is a display text that cannot be read at
    all. A missing display text is trusted: that is the normal case.
    Every ``None`` result logs a WARNING the first time for a device, ending with
    ``outcome`` so the message says what the caller did instead. A later unusable
    read logs nothing, or ``repeat_message`` (one ``%s`` for the device name) at
    INFO when given: for a caller that sends no command, where silence would leave
    the user with neither a command nor a log line. A usable read forgets the
    device, so the next bad episode warns again.
    """
    try:
        shown_on = indigo_dev.onState
    except Exception as exc:  # pylint: disable=broad-except
        # Absorbing: any failure reading the shown state. Safe because every
        # caller takes a defined fallback and the failure is warned about.
        warn_unusable_state(indigo_dev, f"reading onState raised {exc!r}", outcome, repeat_message)
        return None
    if not isinstance(shown_on, bool):
        warn_unusable_state(indigo_dev, f"onState is {shown_on!r}", outcome, repeat_message)
        return None
    try:
        states = getattr(indigo_dev, "states", None)  # a stand-in without states: no text
        displayed = None if states is None else states.get("onOffState.ui")
    except Exception as exc:  # pylint: disable=broad-except
        # Absorbing, and failing closed like the onState read above: a display text that
        # cannot be read cannot vouch for the bool, and the callers take a defined fallback.
        warn_unusable_state(indigo_dev, f"reading the onOffState display text raised {exc!r}",
                             outcome, repeat_message)
        return None
    if displayed == "unknown":
        # #397, ADR-0022: the plugin is saying this state is no longer being reported, so the
        # stored bool may be stale. Same treatment as a state that is not a bool.
        warn_unusable_state(indigo_dev, 'onOffState is shown as "unknown"', outcome, repeat_message)
        return None
    TOGGLE_FALLBACK_WARNED.discard(_device_key(indigo_dev)[0])
    return shown_on


def _device_key(indigo_dev: Any) -> tuple[Any, str]:
    """``(key, name)`` for the warn-once memory; never raises."""
    try:
        return indigo_dev.id, indigo_dev.name
    except Exception:  # pylint: disable=broad-except
        # Absorbing: bookkeeping must never be the thing that fails a Toggle.
        return ("obj", id(indigo_dev)), "<unknown device>"


def warn_unusable_state(indigo_dev: Any, problem: str, outcome: str,
                         repeat_message: Optional[str] = None) -> None:
    """Warn (once per device) that Toggle had no usable shown state."""
    log = logging.getLogger("Plugin")
    key, name = _device_key(indigo_dev)
    if key not in TOGGLE_FALLBACK_WARNED:
        TOGGLE_FALLBACK_WARNED.add(key)
        log.warning(
            'Toggle "%s": no usable on/off state to toggle from (%s), so %s',
            name, problem, outcome)
    elif repeat_message:
        log.info(repeat_message, name)


def toggle_command_name(indigo_dev: Any) -> str:
    """OnOff command that an Indigo *Toggle* should send (issue #367).

    Matter's own ``Toggle`` flips what the DEVICE believes, which is the
    opposite of what Indigo's screen promised when the two disagree (an IKEA
    KAJPLATS bulb keeps reporting on while dark after a power cut). So Toggle is
    resolved from the on/off state Indigo SHOWS: ``Off`` if shown on, ``On`` if
    shown off. ``Toggle`` is only a defensive fallback, not expected on real
    relay/dimmer devices (their state is seeded at creation): see
    :func:`shown_on_state` for what counts as unusable.

    Deliberately reads ``onState`` (on/off), never brightness, and ignores
    ``errorState``: an unreachable device is toggled from its last shown state,
    exactly as before.
    """
    shown_on = shown_on_state(indigo_dev)
    if shown_on is None:
        return "Toggle"
    command = "Off" if shown_on else "On"
    try:
        name = indigo_dev.name
    except Exception:  # pylint: disable=broad-except
        name = "?"  # the debug line must never fail a Toggle
    logging.getLogger("Plugin").debug(
        'Toggle "%s": shown %s, sending %s', name, "on" if shown_on else "off", command)
    return command


class ClusterHandler(ABC):
    """Maps a Matter cluster to Indigo device(s), state, and actions."""

    #: Matter cluster id. 0 is a sentinel meaning "subclass forgot to set it";
    #: HandlerRegistry asserts this is non-zero at registration.
    cluster_id: int = 0
    cluster_name: str = ""
    #: Indigo deviceTypeId this handler owns (for action dispatch).
    device_type_id: str = ""
    #: A node-scoped cluster (e.g. PowerSource) lives on a different endpoint
    #: than the device(s) it augments, so dispatch fans its updates out to ALL
    #: of the node's Indigo devices rather than just the one at the event's
    #: endpoint.
    node_scoped: bool = False
    #: Whether this handler gives a JSON null attribute value a meaning of its
    #: own. Default False: null means "no value known" (matter-server 1.5.0+ sends
    #: one when an attribute is REMOVED from a node, #374), and ``device_sync``
    #: then drops the update before it reaches the handler, so the last known
    #: state stays (for the states in ``unknown_on_null`` its display text also becomes
    #: "unknown", #397). Only a handler that reads null as information sets True.
    accepts_null: bool = False
    #: Attribute ids for which a null carries meaning, for a handler where that is
    #: true of some attributes only (OnOff: a null StartUpOnOff is "restore the
    #: previous state", a null OnOff is still "no value known").
    accepts_null_attributes: frozenset = frozenset()
    #: Per attribute id, the state keys that SHOW "unknown" while that attribute reports null
    #: (#397, ADR-0022): the stored value is kept, only its display text changes. An attribute not
    #: listed keeps #374's behaviour (dropped, last value stays, one INFO per run). The default
    #: :meth:`null_scope_keys` reads this table; :meth:`null_state_keys` is what ``device_sync``
    #: calls and a handler may override either (``_SensorHandler`` does, via
    #: ``flags_null_as_unknown``). Writable-setting states are never listed (ADR-0020).
    unknown_on_null: dict = {}

    def unrepresentable_setting(self, indigo_dev: Any, attribute_id: int, value: Any) -> Any:
        """The writable setting whose non-null report *value* cannot be shown as a state, else None.

        Default: none. A handler that writes setting states overrides it (``LevelControlHandler``).
        """
        return None

    def null_scope_keys(self, attribute_id: int) -> tuple:
        """The state keys this handler declares for a null *attribute_id*, whether or not the
        device has them. Non-empty means "in scope for showing unknown"."""
        return tuple(self.unknown_on_null.get(attribute_id, ()))

    def null_state_keys(self, indigo_dev: Any, attribute_id: int) -> tuple:
        """The states of *indigo_dev* to flag "unknown" for a null *attribute_id*.

        The declared scope filtered to keys the device actually carries (a relay has no
        ``curEnergyLevel`` unless it has a meter).
        """
        held = getattr(indigo_dev, "states", {})
        return tuple(key for key in self.null_scope_keys(attribute_id) if key in held)
    #: Display-capability props every device this handler creates must carry.
    #: Indigo applies Supports*/subtype capabilities via creation props, not
    #: Devices.xml statics, for API-created devices (the colour lesson;
    #: issue #56 for the sensor family). These are
    #: also re-asserted on existing devices by device_sync's reconcile
    #: self-heal, so they must be static truths of the device type, not
    #: per-node capabilities (those belong in create_indigo_devices).
    display_props: dict = {}

    def is_primary_for(self, node: Any, endpoint: Any) -> bool:  # noqa: D401
        """Whether this handler creates the device for *endpoint*.

        Default: primary. Handlers that defer to a richer handler on the same
        endpoint (e.g. OnOff deferring to LevelControl) override this.
        """
        return True

    @abstractmethod
    def create_indigo_devices(self, node: Any, endpoint: Any) -> list[IndigoDeviceSpec]:
        """Build Indigo device spec(s) for an endpoint exposing this cluster."""

    @abstractmethod
    def attributes_to_subscribe(self) -> list[int]:
        """Attribute ids to subscribe to on this cluster."""

    @abstractmethod
    def on_attribute_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        """Translate a Matter attribute change to Indigo state updates."""

    def format_kv(self, states: dict) -> list:
        """Turn a ``{state_key: value}`` dict into an Indigo ``updateStatesOnServer``
        kvlist.

        The default is a plain ``[{"key": k, "value": v}, …]`` — identical to
        the bare mapping callers used before this hook existed.  Override to
        attach ``uiValue`` / ``decimalPlaces`` so a numeric state renders at a
        sensible precision in the Indigo UI instead of the raw float
        (a ``round(x, 2)`` still displays as ``21.340000000001`` without it —
        the 6-dp problem).  ``device_sync`` calls this for every state write a
        handler produces, so formatting lives next to the cluster that owns the
        value rather than in the generic write seam.
        """
        return [{"key": key, "value": value} for key, value in states.items()]

    def on_node_event(self, indigo_dev: Any, event_id: int, data: Any) -> dict:
        """Translate a Matter cluster event to Indigo state updates.

        Called when the server sends a ``node_event`` frame for a cluster this
        handler owns.  The difference from :meth:`on_attribute_update`:

        - ``on_attribute_update`` fires on *attribute* changes — persistent,
          readable state (OnOff, CurrentLevel, Temperature…).
        - ``on_node_event`` fires on *cluster events* — transient, edge-triggered
          signals such as button presses (GenericSwitch), lock operations
          (DoorLock AccessControlEntryChanged), or occupancy-zone crossings.
          These are not stored in the device's attribute table; they arrive as
          momentary events and must be mapped to Indigo state updates if the
          handler wants them visible to Indigo triggers.

        Default: returns ``{}`` (no-op) so existing handlers need no changes.
        Override in handlers that subscribe to cluster events (e.g.
        :class:`~matter_handlers.generic_switch.GenericSwitchHandler`).
        """
        return {}  # noqa: D401

    @abstractmethod
    def handle_indigo_action(self, indigo_dev: Any, action: Any) -> Optional[Union[MatterAction, list]]:
        """Translate an Indigo device action to a Matter command or attribute
        write. ``None`` or ``[]`` mean "no command for this action": the plugin logs that. A
        handler that sends nothing AND has already told the user why returns
        :class:`NothingSentLogged` so no second line is added. May return a LIST of
        actions for composite operations (e.g. the colour W slider = colour-temperature
        mode + level); the plugin sends them sequentially, each individually acked."""
