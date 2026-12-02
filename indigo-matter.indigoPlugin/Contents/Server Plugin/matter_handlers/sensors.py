"""Sensor clusters → Indigo sensor devices (read-only).

Each sensor cluster maps a single measured attribute to one Indigo sensor state.
Sensors are additive per endpoint — a combined temperature+humidity device
produces two Indigo sensors (the registry collects all matching handlers).

Cluster / attribute / encoding (Matter spec):
  TemperatureMeasurement   0x0402  MeasuredValue(0)  int16,   0.01 °C
  RelativeHumidityMeasure  0x0405  MeasuredValue(0)  uint16,  0.01 %RH
  OccupancySensing         0x0406  Occupancy(0)      bitmap8, bit0 = occupied
                                   HoldTime(3)       uint16,  seconds (writable
                                                     setting — see settings.py)
  BooleanState             0x0045  StateValue(0)     bool     (contact)
  IlluminanceMeasurement   0x0400  MeasuredValue(0)  uint16,  10000*log10(lux)+1
  PressureMeasurement      0x0403  MeasuredValue(0)  int16,   0.1 kPa (= 1 hPa)
  FlowMeasurement          0x0404  MeasuredValue(0)  uint16,  0.1 m³/h
"""
from __future__ import annotations

from typing import Any, Optional

from .base import ClusterHandler, IndigoDeviceSpec, MatterCommand, base_props
from .settings import ATTR_HOLD_TIME

ATTR_MEASURED_VALUE = 0x0000


class _SensorHandler(ClusterHandler):
    """Base for read-only single-attribute sensors."""

    measured_attr = ATTR_MEASURED_VALUE
    state_key = "sensorValue"
    # Indigo derives a sensor's list display from SupportsSensorValue /
    # SupportsOnState props, not from Devices.xml <UiDisplayStateId>, for
    # API-created devices — without these the built-in default
    # (SupportsOnState=True) makes value sensors display "off" forever
    # (issue #56). Binary subclasses override with the on/off pair.
    display_props = {"SupportsSensorValue": True, "SupportsOnState": False}
    #: UI display precision + unit suffix for the numeric reading.  Without a
    #: uiValue/decimalPlaces Indigo renders the raw float — a rounded 21.34 can
    #: still show as 21.340000000001 (the 6-dp problem).  ``decimal_places=None``
    #: (the boolean sensors below) means "don't format" — the value passes
    #: through unchanged so the on/off display is untouched.
    decimal_places: Optional[int] = None
    unit: str = ""
    #: A numeric measurement whose null reading shows "unknown" (#397); False for the
    #: on/off and enum sensors, whose nulls keep today's silent drop.
    flags_null_as_unknown: bool = False

    def null_state_keys(self, indigo_dev: Any, attribute_id: int) -> tuple:
        if self.flags_null_as_unknown and attribute_id == self.measured_attr:
            return (self.state_key,) if self.state_key in getattr(indigo_dev, "states", {}) else ()
        return super().null_state_keys(indigo_dev, attribute_id)

    def format_kv(self, states: dict) -> list:
        out: list = []
        for key, value in states.items():
            entry = {"key": key, "value": value}
            if (key == self.state_key and self.decimal_places is not None
                    and isinstance(value, (int, float)) and not isinstance(value, bool)):
                entry["decimalPlaces"] = self.decimal_places
                entry["uiValue"] = f"{value:.{self.decimal_places}f}{self.unit}"
            out.append(entry)
        return out

    def create_indigo_devices(self, node: Any, endpoint: Any) -> list[IndigoDeviceSpec]:
        name = node.suggested_name or node.product_name or f"Matter {node.node_id}"
        return [
            IndigoDeviceSpec(
                device_type_id=self.device_type_id,
                name=name,
                props={**base_props(node, endpoint), **self.display_props},
                initial_states={self.state_key: 0},
            )
        ]

    def attributes_to_subscribe(self) -> list[int]:
        return [self.measured_attr]

    def on_attribute_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        if attribute_id == self.measured_attr and value is not None:
            return {self.state_key: self.transform(value)}
        return {}

    def transform(self, value: Any) -> Any:  # noqa: D401
        return value

    def handle_indigo_action(self, indigo_dev: Any, action: Any) -> Optional[MatterCommand]:
        return None  # sensors are read-only


class TemperatureHandler(_SensorHandler):
    cluster_id = 0x0402
    cluster_name = "TemperatureMeasurement"
    flags_null_as_unknown = True
    device_type_id = "matterTemperatureSensor"
    decimal_places = 1
    unit = " °C"

    def transform(self, value: Any) -> float:
        return round(int(value) / 100.0, 2)  # 0.01 °C → °C


class HumidityHandler(_SensorHandler):
    cluster_id = 0x0405
    cluster_name = "RelativeHumidityMeasurement"
    flags_null_as_unknown = True
    device_type_id = "matterHumiditySensor"
    decimal_places = 1
    unit = "%"

    def transform(self, value: Any) -> float:
        return round(int(value) / 100.0, 1)  # 0.01 %RH → %RH


class OccupancyHandler(_SensorHandler):
    cluster_id = 0x0406
    cluster_name = "OccupancySensing"
    device_type_id = "matterMotionSensor"
    state_key = "onOffState"
    display_props = {"SupportsOnState": True, "SupportsSensorValue": False}

    def transform(self, value: Any) -> bool:
        return bool(int(value) & 0x01)  # bit0 = occupied

    def attributes_to_subscribe(self) -> list[int]:
        # HoldTime rides along with Occupancy so the Edit Device dialog can show
        # the CURRENT hold time without a live read: the dialog opens on the
        # Indigo UI thread, and a read from a sleepy Thread device is seconds
        # (issue #186). Subscribing keeps the state honest for free — including
        # when the value is changed from another ecosystem, which for a
        # multi-admin device happens without Indigo being involved at all.
        return [self.measured_attr, ATTR_HOLD_TIME]

    def on_attribute_update(self, indigo_dev: Any, attribute_id: int, value: Any) -> dict:
        if attribute_id == ATTR_HOLD_TIME:
            if value is None:
                return {}
            try:
                hold = int(value)
            except (TypeError, ValueError):
                return {}
            # Guard: pre-#186 devices have no holdTime state until Indigo
            # rebuilds their state list (deviceStartComm's
            # stateListOrDisplayStateIdChanged) — mirrors the sensitivityLevel
            # guard in boolean_state_config for the same reason.
            if "holdTime" not in getattr(indigo_dev, "states", {}):
                return {}
            return {"holdTime": hold}
        return super().on_attribute_update(indigo_dev, attribute_id, value)


class ContactHandler(_SensorHandler):
    cluster_id = 0x0045
    cluster_name = "BooleanState"
    device_type_id = "matterContactSensor"
    state_key = "onOffState"
    display_props = {"SupportsOnState": True, "SupportsSensorValue": False}

    def transform(self, value: Any) -> bool:
        return bool(value)


class IlluminanceHandler(_SensorHandler):
    cluster_id = 0x0400
    cluster_name = "IlluminanceMeasurement"
    flags_null_as_unknown = True
    device_type_id = "matterIlluminanceSensor"
    decimal_places = 0
    unit = " lux"

    def transform(self, value: Any) -> float:
        raw = int(value)
        if raw <= 0:
            return 0.0  # 0 = unknown/invalid per spec
        return round(10 ** ((raw - 1) / 10000.0), 1)  # → lux


class PressureHandler(_SensorHandler):
    cluster_id = 0x0403
    cluster_name = "PressureMeasurement"
    flags_null_as_unknown = True
    device_type_id = "matterPressureSensor"
    decimal_places = 0
    unit = " hPa"

    def transform(self, value: Any) -> float:
        # MeasuredValue is int16 in units of 0.1 kPa.
        # 0.1 kPa = 1 hPa (= 1 mbar), so the unit conversion is an identity:
        # sensorValue (hPa) = raw as a float.
        # e.g. sea-level standard: raw 1013 → 1013.0 hPa
        return float(int(value))


class FlowHandler(_SensorHandler):
    cluster_id = 0x0404
    cluster_name = "FlowMeasurement"
    flags_null_as_unknown = True
    device_type_id = "matterFlowSensor"
    decimal_places = 1
    unit = " m³/h"

    def transform(self, value: Any) -> float:
        # MeasuredValue is uint16 in units of 0.1 m³/h.
        # e.g. raw 25 → 2.5 m³/h
        return round(int(value) / 10.0, 1)
