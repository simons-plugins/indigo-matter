"""LevelControl cluster (0x0008) → Indigo Dimmer.

Owns an endpoint that has OnOff + LevelControl but NOT ColorControl (the color
handler takes precedence when ColorControl is present). Handles on/off and
brightness; attribute updates for OnOff (cluster 6) are dispatched to the OnOff
handler by cluster id, and LevelControl (cluster 8) here.

Matter CurrentLevel is 0–254; Indigo brightness is 0–100.
"""
from __future__ import annotations

from typing import Any, Optional

from .base import (
    ENDPOINT_OWNER_CLUSTERS,
    ClusterHandler,
    IndigoDeviceSpec,
    MatterCommand,
    base_props,
    node_endpoint,
    toggle_command_name,
)
from .electrical import meter_props
from .settings import ATTR_START_UP_CURRENT_LEVEL, SETTINGS

CLUSTER_ON_OFF = 0x0006
CLUSTER_LEVEL_CONTROL = 0x0008
CLUSTER_COLOR_CONTROL = 0x0300


def level_to_pct(level: int) -> int:
    return max(0, min(100, round(level * 100 / 254)))


def pct_to_level(pct: float) -> int:
    return max(0, min(254, round(pct * 254 / 100)))


class LevelControlHandler(ClusterHandler):
    cluster_id = 0x0008
    cluster_name = "LevelControl"
    device_type_id = "matterDimmer"

    ATTR_CURRENT_LEVEL = 0x0000

    #: Attribute id → Indigo state, for the writable settings on THIS cluster (#441):
    #: StartUpCurrentLevel. Served on a colour dimmer too - its LevelControl updates reach
    #: its one device through ``device_sync._lookup_for_cluster``'s single-device fallback,
    #: the same way CurrentLevel's do. ``ColorControlHandler`` inherits this class and
    #: overrides all three tables below for ITS cluster (0x4000 means something else there).
    SETTING_STATES = {
        ATTR_START_UP_CURRENT_LEVEL: "startUpCurrentLevel",
    }

    #: Settings on this cluster, by attribute id - for their null and unit handling.
    _SETTINGS_BY_ATTRIBUTE = {s.attribute: s for s in SETTINGS if s.cluster == CLUSTER_LEVEL_CONTROL}

    #: A null on these is an answer (the setting declares what it means: "previous"), so
    #: ``device_sync`` lets it through; a null CurrentLevel is still dropped (#374).
    accepts_null_attributes = frozenset(
        a for a, s in _SETTINGS_BY_ATTRIBUTE.items() if s.null_state is not None)

    def is_primary_for(self, node: Any, endpoint: Any) -> bool:
        # ColorControl present → the color handler owns this endpoint. A rich
        # actuator cluster present → that handler owns it (a covering's lift
        # or a fan's speed is driven through its own cluster, not LevelControl)
        # and a standalone dimmer would be a duplicate (issue #58).
        if endpoint.has(CLUSTER_COLOR_CONTROL):
            return False
        return not any(endpoint.has(c) for c in ENDPOINT_OWNER_CLUSTERS)

    def create_indigo_devices(self, node: Any, endpoint: Any) -> list[IndigoDeviceSpec]:
        if not self.is_primary_for(node, endpoint):
            return []
        name = node.suggested_name or node.product_name or f"Matter {node.node_id}"
        props: dict = base_props(node, endpoint)
        # See electrical.meter_props for why these must be set at creation.
        props.update(meter_props(endpoint))
        return [
            IndigoDeviceSpec(
                device_type_id=self.device_type_id,
                name=name,
                props=props,
                initial_states={"onOffState": False, "brightnessLevel": 0},
            )
        ]

    def attributes_to_subscribe(self) -> list[int]:
        return [self.ATTR_CURRENT_LEVEL, *self.SETTING_STATES]

    def on_attribute_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        if attribute_id == self.ATTR_CURRENT_LEVEL and value is not None:
            return {"brightnessLevel": level_to_pct(int(value))}
        if attribute_id in self.SETTING_STATES:
            return self._setting_update(indigo_dev, attribute_id, value)
        return {}

    def _setting_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        """A writable setting's report as a state, in DISPLAY units (#441).

        The one place a report becomes a setting state (the write path's counterpart is
        ``device_settings.apply_setting``): ``from_wire`` converts, and a null is recorded
        as the setting's ``null_state``. Writes nothing for a device fielded before the
        state existed (no such key in ``dev.states`` until ``deviceStartComm`` rebuilds the
        state list - same reason as ``holdTime``) and nothing for a value that is no number:
        there is no state value that means it.
        """
        state_key = self.SETTING_STATES[attribute_id]
        if state_key not in (getattr(indigo_dev, "states", {}) or {}):
            return {}
        setting = self._SETTINGS_BY_ATTRIBUTE[attribute_id]
        if value is None:
            return {state_key: setting.null_state} if setting.null_state is not None else {}
        number = self._wire_number(setting, value)
        if number is None:
            # Not a value this attribute can hold (a colour temperature of 0 mireds, a level of
            # 255, or no number at all): converted, it would record a reading the device never
            # made ("0 K", a clamped 100%). ``device_sync`` marks the setting unread (see
            # ``unrepresentable_setting``), so the state is not left vouching for an older value.
            return {}
        return {state_key: setting.display_value(number)}

    @staticmethod
    def _wire_number(setting: Any, value: Any) -> Optional[int]:
        """*value* as a wire integer the attribute can hold, else None."""
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if setting.wire_plausible(number) else None

    def unrepresentable_setting(self, indigo_dev: Any, attribute_id: int, value: Any) -> Any:
        """The setting whose report *value* cannot be shown as a state, else None.

        A non-null report that is no number, or a number outside the attribute's wire range
        (a lamp that ships ``StartUpColorTemperatureMireds`` = 0). ``_setting_update`` writes
        nothing for it, which alone would leave the OLD state and "read this run" status
        vouching for a value the device no longer holds; ``device_sync`` uses this to
        un-read the setting instead. None when the device lacks the state (nothing to mark).
        """
        if value is None or attribute_id not in self.SETTING_STATES:
            return None
        if self.SETTING_STATES[attribute_id] not in (getattr(indigo_dev, "states", {}) or {}):
            return None
        setting = self._SETTINGS_BY_ATTRIBUTE[attribute_id]
        return setting if self._wire_number(setting, value) is None else None

    def format_kv(self, states: dict) -> list:
        """Attach the null state's display string ("previous brightness")."""
        by_key = {s.key: s for s in self._SETTINGS_BY_ATTRIBUTE.values()}
        return [by_key[key].state_entry(value) if key in by_key
                else {"key": key, "value": value} for key, value in states.items()]

    def handle_indigo_action(self, indigo_dev: Any, action: Any) -> Optional[MatterCommand]:
        import indigo  # provided by the Indigo runtime (and the test mock)
        node_id, endpoint_id = node_endpoint(indigo_dev)
        device_action = action.deviceAction

        # On/off route through the OnOff cluster.
        if device_action == indigo.kDeviceAction.TurnOn:
            return self._onoff(node_id, endpoint_id, "On")
        if device_action == indigo.kDeviceAction.TurnOff:
            return self._onoff(node_id, endpoint_id, "Off")
        if device_action == indigo.kDeviceAction.Toggle:
            return self._onoff(node_id, endpoint_id, toggle_command_name(indigo_dev))

        # Brightness routes through LevelControl (MoveToLevelWithOnOff so 0 turns off
        # and >0 turns on).
        if device_action == indigo.kDeviceAction.SetBrightness:
            return self._set_level(node_id, endpoint_id, action.actionValue)
        if device_action == indigo.kDeviceAction.BrightenBy:
            return self._set_level(node_id, endpoint_id, min(indigo_dev.brightness + action.actionValue, 100))
        if device_action == indigo.kDeviceAction.DimBy:
            return self._set_level(node_id, endpoint_id, max(indigo_dev.brightness - action.actionValue, 0))
        return None

    @staticmethod
    def _onoff(node_id: int, endpoint_id: int, command: str) -> MatterCommand:
        return MatterCommand(node_id=node_id, endpoint=endpoint_id,
                             cluster=CLUSTER_ON_OFF, command=command, args={})

    def _set_level(self, node_id: int, endpoint_id: int, pct: float) -> MatterCommand:
        # Always the LevelControl cluster — NOT self.cluster_id, which is 0x0300
        # when this method is inherited by ColorControlHandler.
        return MatterCommand(
            node_id=node_id, endpoint=endpoint_id, cluster=CLUSTER_LEVEL_CONTROL,
            command="MoveToLevelWithOnOff",
            args={"level": pct_to_level(pct), "transitionTime": 0,
                  "optionsMask": 0, "optionsOverride": 0},
        )
