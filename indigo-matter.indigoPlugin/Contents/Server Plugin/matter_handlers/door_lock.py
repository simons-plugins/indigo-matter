"""DoorLock cluster (0x0101) → Indigo Relay device.

Matter DoorLock maps to an Indigo relay where **on = locked** and **off = unlocked**.
This gives lock/unlock buttons, triggers, and control-page support natively.

A custom ``lockState`` string state (locked / unlocked / jammed) is maintained
alongside ``onOffState`` for finer trigger conditions.

Commands arrive as cluster invokes (same pattern as OnOff):

- LockDoor   (0x00) — sent without a PIN
- UnlockDoor (0x01) — sent without a PIN

Sending no PIN works only while the lock's RequirePinForRemoteOperation (0x0033)
is off. Another ecosystem can switch it on, after which the lock refuses every
command Indigo sends (issue #389). The attribute is read as STATUS ONLY — never
written, never offered as a setting, never an Indigo state: ``on_attribute_update``
remembers it per lock so a warning and the command-failure line can explain the
refusal (``requires_pin``).

The DoorLock cluster has no Toggle command, so Toggle is resolved from the
current Indigo device state rather than delegated to the device.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from .base import (
    ClusterHandler, IndigoDeviceSpec, MatterCommand, base_props, node_endpoint, shown_on_state,
    warn_unusable_state,
)
from .settings import (
    ATTR_AUTO_RELOCK_TIME,
    ATTR_USER_CODE_TEMPORARY_DISABLE_TIME,
    ATTR_WRONG_CODE_ENTRY_LIMIT,
)

CLUSTER_DOOR_LOCK = 0x0101

#: LockState attribute id (DoorLock cluster, mandatory, nullable).
ATTR_LOCK_STATE = 0x0000

#: RequirePinForRemoteOperation attribute id (DoorLock cluster, boolean). Status only.
ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION = 0x0033

#: LockState enum values (Matter spec §5.2.5.1):
#:   0 = NotFullyLocked, 1 = Locked, 2 = Unlocked; None = null (nullable attr).
_LOCK_STATE_LOCKED = 1
_LOCK_STATE_UNLOCKED = 2
_LOCK_STATE_NOT_FULLY_LOCKED = 0


def pin_required_message(lock_name: str) -> str:
    """The one-time WARNING for a lock found to require a PIN for remote operation."""
    return (f'The lock "{lock_name}" requires a PIN for remote operation, and Indigo sends no PIN, '
            "so lock and unlock from Indigo will be refused. Turn that setting off in the app "
            "that turned it on.")


#: Appended to a command-failure line for such a lock. Worded as a standing fact, not as
#: the cause: the failure may be anything (a downed matter-server included).
PIN_FAILURE_NOTE = ("Note: this lock is set to require a PIN for remote operation and Indigo sends none, "
                    "which on its own makes lock and unlock fail. Turn that setting off in the app "
                    "that turned it on.")


def _as_bool(value: Any) -> Optional[bool]:
    """A real boolean (or 0/1) as bool; anything else is None, meaning unknown."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return None


def _shown_unknown(indigo_dev: Any, state_key: str) -> bool:
    """True when the state's display text is "unknown" (#397). Unreadable counts as unknown."""
    try:
        states = getattr(indigo_dev, "states", None)  # a stand-in without states: no text
        return states is not None and states.get(f"{state_key}.ui") == "unknown"
    except Exception:  # pylint: disable=broad-except
        # Absorbing: a display text that cannot be read cannot vouch for the state, and the
        # caller's fallback (LockDoor) is the safe direction.
        return True


class DoorLockHandler(ClusterHandler):
    cluster_id = CLUSTER_DOOR_LOCK
    cluster_name = "DoorLock"
    device_type_id = "matterLock"

    CMD_LOCK = "LockDoor"
    CMD_UNLOCK = "UnlockDoor"
    # A null LockState shows "unknown" on both lock states (#397, ADR-0022).
    unknown_on_null = {ATTR_LOCK_STATE: ("onOffState", "lockState")}

    def __init__(self) -> None:
        # Indigo device id -> last known RequirePinForRemoteOperation. In memory only.
        # Filled from the node snapshot or a live report; a lock that was unreachable at
        # start-up is primed by _prime_settings_only, which skips 0x0033, so it stays
        # "unknown" (absent here) until it reconnects or reports.
        self._require_pin: dict[int, bool] = {}

    def create_indigo_devices(self, node: Any, endpoint: Any) -> list[IndigoDeviceSpec]:
        name = node.suggested_name or node.product_name or f"Matter Lock {node.node_id}"
        return [
            IndigoDeviceSpec(
                device_type_id=self.device_type_id,
                name=name,
                props={
                    **base_props(node, endpoint),
                    # Indigo does not apply static Devices.xml <IsLockSubType> to
                    # API-created devices; set it here so the device gets the lock
                    # UI (Lock/Unlock buttons, triggers, control-page) instead of
                    # the generic switch UI — same pattern as ColorControlHandler
                    # sets SupportsColor/SupportsRGB in props (issue #56).
                    "IsLockSubType": True,
                },
                initial_states={},  # defer to first attribute_updated from matter-server
            )
        ]

    #: Attribute id → Indigo state, for the writable DoorLock settings (issue
    #: #368), so the Edit Device dialog can show the current value without a live
    #: read and a change made from another ecosystem still arrives. Same shape as
    #: ``OnOffHandler.SETTING_STATES``. RequirePinForRemoteOperation and
    #: OperatingMode are deliberately absent — see ``settings.py``.
    SETTING_STATES = {
        ATTR_AUTO_RELOCK_TIME: "autoRelockTime",
        ATTR_WRONG_CODE_ENTRY_LIMIT: "wrongCodeEntryLimit",
        ATTR_USER_CODE_TEMPORARY_DISABLE_TIME: "userCodeTemporaryDisableTime",
    }

    def attributes_to_subscribe(self) -> list[int]:
        return [ATTR_LOCK_STATE, ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION, *self.SETTING_STATES]

    def forget(self, dev_id: int) -> None:
        """Drop what is remembered for a device (its node was replaced: the new node
        may not expose 0x0033, and the old node's True must not outlive it)."""
        self._require_pin.pop(dev_id, None)

    def requires_pin(self, indigo_dev: Any) -> bool:
        """True only on positive knowledge that this lock requires a PIN for remote operation."""
        return self._require_pin.get(indigo_dev.id, False)

    def _note_require_pin(self, indigo_dev: Any, value: Any) -> None:
        known = _as_bool(value)
        if known is None:
            # Not a bool (a null is dropped upstream by device_sync._drop_null): unknown,
            # earlier knowledge kept.
            logging.getLogger("Plugin").debug(
                'lock "%s": ignoring unparseable RequirePinForRemoteOperation value %r',
                indigo_dev.name, value)
            return
        was_known_true = self._require_pin.get(indigo_dev.id, False)
        self._require_pin[indigo_dev.id] = known
        if known and not was_known_true:
            logging.getLogger("Plugin").warning(pin_required_message(indigo_dev.name))

    def _setting_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        state_key = self.SETTING_STATES.get(attribute_id)
        if state_key is None or value is None:
            return {}
        try:
            number = int(value)
        except (TypeError, ValueError):
            return {}  # not a number: leave the state alone rather than invent one
        # Locks fielded before #368 have no such state until Indigo rebuilds
        # their state list (deviceStartComm) — writing an undeclared key errors.
        if state_key not in getattr(indigo_dev, "states", {}):
            return {}
        return {state_key: number}

    def on_attribute_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        if attribute_id == ATTR_REQUIRE_PIN_FOR_REMOTE_OPERATION:
            self._note_require_pin(indigo_dev, value)
            return {}  # status only: no Indigo state
        if attribute_id != ATTR_LOCK_STATE:
            return self._setting_update(indigo_dev, attribute_id, value)

        if value is None:
            # Nullable attribute — do NOT fabricate a state from a null value;
            # leaving the current Indigo state unchanged is safer than guessing. (device_sync
            # drops a null before it gets here and marks both lock states "unknown", #397.)
            return {}

        # Coerce to int: matter-server may deliver the attribute as a float or
        # string (e.g. "1", 1.0) — same codebase-wide idiom as sensors.py and
        # thermostat.py use for every numeric attribute comparison.
        ivalue = int(value)

        if ivalue == _LOCK_STATE_LOCKED:
            return {"onOffState": True, "lockState": "locked"}

        if ivalue == _LOCK_STATE_UNLOCKED:
            return {"onOffState": False, "lockState": "unlocked"}

        # ivalue == _LOCK_STATE_NOT_FULLY_LOCKED (0) or any unexpected numeric value.
        # Treated as "not locked" (off) with a jammed indicator.
        # NOTE: surfacing jammed as an Indigo *error* state needs a handler-contract
        # change (setErrorStateOnServer) and is deliberately deferred.
        return {"onOffState": False, "lockState": "jammed"}

    def handle_indigo_action(self, indigo_dev: Any, action: Any) -> Optional[MatterCommand]:
        import indigo  # provided by the Indigo runtime (and the test mock)
        node_id, endpoint_id = node_endpoint(indigo_dev)
        device_action = action.deviceAction

        if device_action == indigo.kDeviceAction.Lock:
            # Lock sub-type devices receive Lock/Unlock from Indigo's lock UI.
            command = self.CMD_LOCK
        elif device_action == indigo.kDeviceAction.Unlock:
            command = self.CMD_UNLOCK
        elif device_action == indigo.kDeviceAction.TurnOn:
            # Alias for devices created before the lock sub-type fix, or generic
            # on/off actions fired from scripts/triggers (on = locked).
            command = self.CMD_LOCK
        elif device_action == indigo.kDeviceAction.TurnOff:
            # Alias: off = unlocked.
            command = self.CMD_UNLOCK
        elif device_action == indigo.kDeviceAction.Toggle:
            # Matter DoorLock has no Toggle command — resolve from current device state.
            # on = locked; if currently locked → unlock, else → lock.
            # Anything but a real bool (#384) sends LockDoor, the safe direction, and so does a
            # lock whose onOffState or lockState is shown as "unknown" (#397): the two flag writes
            # are separate, so one may have been refused while the other succeeded.
            outcome = "LockDoor was sent (the safe direction)"
            if _shown_unknown(indigo_dev, "lockState"):
                # Checked BEFORE shown_on_state: a usable onOffState there would forget the
                # device and make this warn on every Toggle instead of once.
                warn_unusable_state(indigo_dev, 'lockState is shown as "unknown"', outcome)
                currently_locked = None
            else:
                currently_locked = shown_on_state(indigo_dev, outcome)
            command = self.CMD_UNLOCK if currently_locked else self.CMD_LOCK
        else:
            return None

        # No PIN argument: the optional PINCode field may be omitted, and both LockDoor
        # and UnlockDoor accept args={} — unless the lock requires a PIN (issue #389).
        return MatterCommand(
            node_id=node_id, endpoint=endpoint_id,
            cluster=CLUSTER_DOOR_LOCK, command=command, args={},
        )
