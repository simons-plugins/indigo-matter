"""Writable device settings — the declarative registry (issue #186).

A *setting* is a writable Matter configuration attribute a user may want to
change: the Aqara FP300's presence hold time and motion sensitivity are the
first two. This is deliberately a different thing from a *reading* (which the
cluster handlers already surface as Indigo states) and from a *control*
(on/off, level, setpoint — Indigo's built-in device actions).

**Why a registry rather than a bespoke action per setting.** Issue #85 set the
first precedent — one custom Indigo action, one callback, one ad-hoc bounds
check, for one attribute. Several more settings are queued (#70 Pump
Configuration, #71 Mode Select, #175 appliance modes, thermostat config), and
that shape scales badly: each one would re-implement the same validation and,
worse, the same read-back verification. Here each setting is a DECLARATION and
the machinery is written once.

Adding a setting is therefore three steps, not two hundred lines:

1. Declare a :class:`DeviceSetting` in :data:`SETTINGS` below.
2. Add its field(s) to the owning device type's ConfigUI in ``Devices.xml``. A
   numeric setting that can also be null ("previous", ``null_writable``, #441)
   takes TWO fields, ``<key>Mode`` (a menu) and ``<key>`` (the typed value), plus
   the usual ``<key>Range`` hint.
3. Declare a ``<State id="…">`` in the same type's ``<States>`` whose id is the
   setting's ``key``. Since #190 that correspondence is load-bearing rather than
   conventional: ``getDeviceStateList`` withdraws states BY SETTING KEY, so a
   key with no matching state silently gates nothing. A parity test enforces it.

Step 2 is unavoidable and worth being honest about: Indigo builds ConfigUI
fields from static XML per device *type*, and unlike device states (which have
``getDeviceStateList``) there is no runtime field injection. So the XML cannot
be generated from these declarations. It is a small cost — settings are
inherently device-type-specific — and no *Python* is needed per setting.

Three rules are enforced here rather than left to call sites, because all three
come from live evidence rather than caution-in-principle (see the issue #186
research doc):

* **Bounds are never a guess.** Every setting declares WHERE its permitted
  values come from — :class:`FromAttribute` (the device reports its own limits),
  :class:`StaticRange` (the spec fixes them) or :class:`EnumValues`. Bounds that
  cannot be resolved mean the setting is not offered at all.
* **A setting the device does not implement is not offered.** The capability
  check is the device's own **AttributeList** (0xFFFB), not a firmware-version
  test and not the presence of a limits attribute — that stood in for it while
  both shipped settings happened to have one, but most settings take their
  bounds from the spec, so "are the limits readable?" cannot answer "does this
  unit have the attribute?". Of four plugs on the dev fabric, two implement
  OnOff's Lighting attributes and two do not; the list is what tells them apart.
* **Every write is verified by reading back.** Aqara firmware can ACK a write
  and silently ignore it, so an unverified write is reported as a FAILURE. That
  logic lives in :func:`verify_write` and has exactly one implementation.

This module is Indigo-free and matter-server-free — pure declarations plus pure
functions over them — so the whole registry is unit-testable without a Matter
stack or an ``indigo`` module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from mired_units import kelvin_to_mireds, mireds_to_kelvin

__all__ = [
    "Bounds", "DeviceSetting", "SETTINGS",
    "FromAttribute", "StaticRange", "EnumValues",
    "parse_limits_struct", "parse_level_count",
    "settings_for_type", "coerce_value", "verify_write", "held_text", "is_null_intent", "implements", "NO_ANSWER",
    "CLUSTER_OCCUPANCY_SENSING", "ATTR_HOLD_TIME", "ATTR_HOLD_TIME_LIMITS",
    "CLUSTER_ON_OFF", "ATTR_START_UP_ON_OFF", "ATTR_ON_TIME", "ATTR_OFF_WAIT_TIME",
    "ATTR_ATTRIBUTE_LIST",
    "CLUSTER_DOOR_LOCK", "ATTR_AUTO_RELOCK_TIME", "ATTR_WRONG_CODE_ENTRY_LIMIT",
    "ATTR_USER_CODE_TEMPORARY_DISABLE_TIME",
    "CLUSTER_LEVEL_CONTROL", "ATTR_START_UP_CURRENT_LEVEL",
    "CLUSTER_COLOR_CONTROL", "ATTR_START_UP_COLOR_TEMPERATURE_MIREDS",
    "ATTR_COLOR_TEMP_PHYSICAL_MIN_MIREDS", "ATTR_COLOR_TEMP_PHYSICAL_MAX_MIREDS",
    "KelvinFromMiredLimits", "limit_attributes", "pct_to_wire_level", "wire_level_to_pct",
]

# OccupancySensing (0x0406) — HoldTime and its limits. Matter 1.4 (cluster
# revision 5). NOT the deprecated 0x0010/0x0011 PIR delays: the FP300 does not
# implement those at all, so code written against them silently does nothing.
CLUSTER_OCCUPANCY_SENSING = 0x0406
ATTR_HOLD_TIME = 0x0003
ATTR_HOLD_TIME_LIMITS = 0x0004

# BooleanStateConfiguration (0x0080). Imported by value rather than from
# boolean_state_config to keep this module free of handler imports (the handlers
# import this one).
CLUSTER_BOOLEAN_STATE_CONFIG = 0x0080
ATTR_CURRENT_SENSITIVITY = 0x0000
ATTR_SUPPORTED_SENSITIVITY_LEVELS = 0x0001

# OnOff (0x0006). All three are conformance LT — mandatory if the Lighting
# feature is supported — so a compliant plug implements all three or none. The
# AttributeList gate decides per unit anyway, because compliance is a claim and
# the device's own list is evidence.
#
# Only StartUpOnOff is a SETTING. OnTime and OffWaitTime are the mandatory
# OnTime/OffWaitTime fields of OnWithTimedOff (command 0x42). The load-bearing
# fact, in matter.js's own words at OnOffServer.js:38-40: "Writes never start a
# countdown — only OnWithTimedOff does." So a pre-set value has no effect
# BEFORE OnWithTimedOff runs; a write DURING Timed On is normative and
# effective (Application Clusters R1.5 §1.5.6.4) — off() then zeroes OnTime,
# inside an `if (this.features.lighting)` guard that every device carrying the
# attribute satisfies (#197, ADR-0005 (superseded by ADR-0006)).
#
# Both ids are kept — deliberately unused for now — because implementing
# OnWithTimedOff as an action would need them, and because a bare 0x4001 in a
# future diff should resolve to a name that carries this warning with it.
CLUSTER_ON_OFF = 0x0006
ATTR_ON_TIME = 0x4001
ATTR_OFF_WAIT_TIME = 0x4002
ATTR_START_UP_ON_OFF = 0x4003

# DoorLock (0x0101) — three of its writable settings (issue #368). Ranges are the
# pinned @matter/model 0.17.8's own (door-lock-cluster.element.js), not guesses:
#
#   AutoRelockTime (0x0023)              uint32, NO constraint; spec text "0=disabled".
#                                        We cap it at 86400 s (see its declaration)
#   WrongCodeEntryLimit (0x0030)         uint8,  constraint "1 to 255" (a 0 write is a
#                                        CONSTRAINT_ERROR per the spec text)
#   UserCodeTemporaryDisableTime (0x0031) uint8, constraint "1 to 255", seconds
#
# Access is "R[W] VM" / "R[W] VA" — Manage / Administer privilege, NOT timed
# writes (no T flag). The plugin's controller is an admin of its own fabric, and
# the write is read back like every other setting, so a lock that refuses (the
# "[W]" means a device may implement the attribute read-only) is reported, not
# assumed.
#
# Deliberately NOT here: OperatingMode (0x0025) needs SupportedOperatingModes
# handling, and RequirePinForRemoteOperation (0x0033) must never be offered —
# the plugin locks and unlocks without a PIN, so turning it on would make the
# lock refuse every command Indigo sends (see settings_report.
# DELIBERATELY_NOT_OFFERED).
CLUSTER_DOOR_LOCK = 0x0101
ATTR_AUTO_RELOCK_TIME = 0x0023
ATTR_WRONG_CODE_ENTRY_LIMIT = 0x0030
ATTR_USER_CODE_TEMPORARY_DISABLE_TIME = 0x0031

# LevelControl (0x0008) StartUpCurrentLevel and ColorControl (0x0300)
# StartUpColorTemperatureMireds (#441) — the lamp's power-restore companions to
# StartUpOnOff. Both are NULLABLE and null means "restore the previous value".
# Imported by value, like the constants above, so this module stays free of
# handler imports (level_control and color_control import THIS module).
#
#   StartUpCurrentLevel (0x4000)  uint8 nullable. Spec: 0 is the "minimum level",
#                                 1..254 a level, null = previous. The setting is
#                                 shown as a percentage (1..100), see below.
#   StartUpColorTemperatureMireds (0x4010)  uint16 nullable, constrained to the
#                                 device's own ColorTempPhysicalMin/MaxMireds
#                                 (0x400B / 0x400C). Shown in kelvin.
CLUSTER_LEVEL_CONTROL = 0x0008
ATTR_START_UP_CURRENT_LEVEL = 0x4000
CLUSTER_COLOR_CONTROL = 0x0300
ATTR_START_UP_COLOR_TEMPERATURE_MIREDS = 0x4010
ATTR_COLOR_TEMP_PHYSICAL_MIN_MIREDS = 0x400B
ATTR_COLOR_TEMP_PHYSICAL_MAX_MIREDS = 0x400C


def pct_to_wire_level(pct: float) -> int:
    """Percent 1..100 → LevelControl wire level 1..254, never 0 and never above 254.

    The same arithmetic as ``level_control.pct_to_level`` (a pinned-equal test holds
    them together; this module cannot import the handler), with 0 excluded: on the
    wire a StartUpCurrentLevel of 0 is the spec's "minimum level", not "off".
    """
    return max(1, min(254, round(pct * 254 / 100)))


def wire_level_to_pct(level: int) -> int:
    """LevelControl wire level → percent 1..100. Wire 0 (the spec's "minimum
    level") and the wire levels that round to 0% all read as 1%, because the
    setting has no 0%: a lamp cannot be configured to come back dark."""
    return max(1, min(100, round(level * 100 / 254)))


#: AttributeList (0xFFFB) — the device's own list of the attribute ids it
#: implements on a cluster. THE capability check: it is what the device says it
#: has, rather than what the spec says it might, and unlike a limits attribute
#: it exists on every cluster so it works for settings whose bounds are fixed by
#: the spec rather than reported per unit.
ATTR_ATTRIBUTE_LIST = 0xFFFB

#: "The device did not answer the read-back at all", kept DISTINCT from ``None``
#: because ``None`` is a legitimate attribute value — StartUpOnOff is nullable
#: ("restore the previous state", quality X). Conflating them reported a write
#: that provably did not land as merely unconfirmed, which is the one firmware
#: behaviour this whole feature exists to expose.
NO_ANSWER = object()


@dataclass(frozen=True)
class Bounds:
    """The values a setting may take.

    A contiguous range by default. ``allowed`` additionally restricts it to a
    specific set, for an enum whose values are not contiguous — validating such
    an attribute on range alone would accept a gap the device will reject.
    """

    minimum: int
    maximum: int
    allowed: Optional[frozenset] = None

    def contains(self, value: int) -> bool:
        """Whether *value* is one the device will accept."""
        if self.allowed is not None:
            return value in self.allowed
        return self.minimum <= value <= self.maximum

    def describe(self) -> str:
        """The range as UI text, e.g. ``1-300``."""
        return f"{self.minimum}-{self.maximum}"


# ---------------------------------------------------------------------------
# Where a setting's bounds come from
#
# Enumerating the Matter data model (tools/enumerate_settings.py) showed the
# FP300's pattern is the RARE one: of 76 writable attributes on the clusters
# this plugin handles, exactly 6 take their bounds from another attribute on the
# device (OccupancySensing.HoldTime, BooleanStateConfiguration.
# CurrentSensitivityLevel, FanControl.SpeedSetting, LevelControl.OnLevel,
# Thermostat.Presets, Thermostat.Schedules) — and all are already shipped or
# accounted for. Most are a range fixed by the spec, an enum, or unbounded. So
# bounds are a declared STRATEGY rather than always a device read, and the
# capability question ("does this unit implement the attribute at all?") is
# answered separately, by the device's own AttributeList.
#
# The count was 57 until #197's review fixed three generator defects (multi-line
# `Attribute(`, the `R[W]` access form, and a last-match-wins property parse).
# The ARGUMENT is unchanged and in fact strengthened — 6 of 76 rather than the
# 2 of 57 ADR-0002/0003 quote (that figure was itself an undercount: four of
# the six were already in the old 57). ADR-0002 and ADR-0003 quote the old
# figure and are immutable; ADR-0006 carries the correction.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FromAttribute:
    """Bounds read from another attribute on the device (HoldTimeLimits…).

    The authoritative case: the device states its own limits, so nothing is
    assumed. Unresolvable limits mean the setting is not offered.
    """

    attribute: int
    parse: Callable[[Any], Optional[Bounds]]

    def resolve(self, cluster: int, limits: Callable) -> Optional[Bounds]:
        """Read and parse the device's limits attribute."""
        raw = limits(cluster, self.attribute)
        return None if raw is None else self.parse(raw)


@dataclass(frozen=True)
class StaticRange:
    """A range fixed by the Matter spec (e.g. WindowCovering Mode, max 15).

    No device read: the spec constrains every conformant implementation, so
    there is no per-unit limits attribute to consult. Weaker evidence than
    :class:`FromAttribute` — a non-conformant device could still reject a value
    in range — which is why the write is verified by read-back regardless.
    """

    minimum: int
    maximum: int

    # pylint: disable=unused-argument
    def resolve(self, cluster: int, limits: Callable) -> Optional[Bounds]:
        """The spec's range — same for every conformant device, so no read."""
        return Bounds(self.minimum, self.maximum)


@dataclass(frozen=True)
class KelvinFromMiredLimits:
    """Kelvin bounds derived from a device's own physical MIRED limits (#441).

    The device states ``ColorTempPhysicalMinMireds`` and ``...MaxMireds``; the
    setting is shown in kelvin, so the range is converted, and converted INWARD:
    the smallest kelvin is ``ceil(1e6 / maxMireds)`` and the largest
    ``floor(1e6 / minMireds)``, which guarantees that EVERY kelvin in the range
    converts (``kelvin_to_mireds``) to a mired value inside the device's own
    ``[min, max]``. Rounding outward would offer a value the device must reject.

    Either limit missing, not a whole number, zero or negative, or min > max
    resolves to None, which means "do not offer the setting" (the same rule as
    :class:`FromAttribute`).

    **Unlike** :class:`FromAttribute`, these limits are NOT evidence that the
    device implements the setting: ColorTempPhysicalMin/MaxMireds exist on every
    colour-temperature light, whether or not it has StartUpColorTemperatureMireds.
    So ``device_settings.offered_settings`` withholds this strategy while the
    AttributeList is unknown, exactly like a spec-fixed one (ADR-0003).
    """

    min_attribute: int
    max_attribute: int

    @property
    def attributes(self) -> tuple:
        """Both limits attributes, for the limits cache to keep."""
        return (self.min_attribute, self.max_attribute)

    def resolve(self, cluster: int, limits: Callable) -> Optional[Bounds]:
        """Read both limits and convert them to a kelvin range."""
        low = _mired_limit(limits(cluster, self.min_attribute))
        high = _mired_limit(limits(cluster, self.max_attribute))
        if low is None or high is None or low > high:
            return None
        kelvin_min = -(-1_000_000 // high)      # ceil
        kelvin_max = 1_000_000 // low           # floor
        if kelvin_min > kelvin_max:
            return None
        return Bounds(kelvin_min, kelvin_max)


def _mired_limit(raw: Any) -> Optional[int]:
    """A device-reported mired limit as a positive int, else None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(raw, float) and raw != number:
        return None
    return number if number > 0 else None


def limit_attributes(bounds: Any) -> tuple:
    """Every device attribute a bounds strategy reads: what the limits cache must keep.

    ``FromAttribute`` names one (``attribute``), :class:`KelvinFromMiredLimits`
    two (``attributes``), the spec-fixed strategies none.
    """
    many = getattr(bounds, "attributes", None)
    if many is not None:
        return tuple(int(a) for a in many)
    one = getattr(bounds, "attribute", None)
    return () if one is None else (int(one),)


@dataclass(frozen=True)
class EnumValues:
    """A spec-defined enum — fixed values with fixed meanings.

    Carries its own labels, unlike :attr:`DeviceSetting.options`, which builds
    them from something the device reports (sensitivity's level count).
    """

    values: tuple

    # pylint: disable=unused-argument
    def resolve(self, cluster: int, limits: Callable) -> Optional[Bounds]:
        """The enum's values — fixed by the spec, so no read."""
        numbers = [int(value) for value, _label in self.values]
        if not numbers:
            return None
        return Bounds(min(numbers), max(numbers), frozenset(numbers))

    # pylint: disable=unused-argument
    def options(self, bounds: Bounds) -> list:
        """Picker rows. The labels are the enum's own, not derived."""
        return [(str(value), label) for value, label in self.values]


def parse_limits_struct(value: Any) -> Optional[Bounds]:
    """Bounds from a Matter limits STRUCT — OccupancySensing's HoldTimeLimits.

    **The wire shape is field-INDEX keys, not names.** The live FP300 reports:

        "1/1030/4": {"0": 1, "1": 300, "2": 10}

    which is ``HoldTimeLimitsStruct{HoldTimeMin=0, HoldTimeMax=1,
    HoldTimeDefault=2}`` — the same index-keyed serialisation matter-server uses
    for every struct (cf. the Descriptor's DeviceTypeList, ``[{"0": 263}]``).
    Verified against the raw ``get_node`` dump, which is the only trustworthy
    source for this: the issue #186 research doc renders the same attribute as
    ``{min: 1, max: 300, default: 10}``, and that is prose about what the fields
    MEAN, not what arrives. Coding against the prose shipped a hold-time field
    that never appeared, because the parse returned None and a setting whose
    bounds are unknown is deliberately not offered.

    Named keys are still accepted as a fallback in case a future matter-server
    resolves struct fields to names. Anything else yields None, which the caller
    turns into "do not offer this setting" rather than a guess.

    Indices 0/1 are min/max **for this struct**; a different limits struct would
    need its own parser rather than reusing this one on the assumption that
    every Matter struct orders its fields that way.
    """
    if not isinstance(value, dict):
        return None
    low = _struct_field(value, 0, "min", "holdTimeMin")
    high = _struct_field(value, 1, "max", "holdTimeMax")
    try:
        low_i, high_i = int(low), int(high)
    except (TypeError, ValueError):
        return None
    if low_i > high_i:
        return None  # a device contradicting itself is not a range to validate against
    return Bounds(low_i, high_i)


def _struct_field(struct: dict, index: int, *names: str) -> Any:
    """One field of a wire struct, by index first and then by any known name.

    JSON object keys are strings, but nothing guarantees a parser has not handed
    back real ints, so both are tried.
    """
    for key in (str(index), index):
        if key in struct:
            return struct[key]
    for name in names:
        if name in struct:
            return struct[name]
    return None


def parse_level_count(value: Any) -> Optional[Bounds]:
    """Bounds from a COUNT of levels — BooleanStateConfiguration's
    SupportedSensitivityLevels, which reads as ``3`` meaning indices 0..2.

    Spec §1.8.6.2 is normative on the ordering: levels *shall* run from 0 =
    least sensitive up to the highest supported value = most sensitive. That is
    a ``shall``, not a convention, which is why :func:`sensitivity_options` can
    label the endpoints without hardware confirmation.
    """
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    if count < 1:
        return None
    return Bounds(0, count - 1)


def sensitivity_options(bounds: Bounds) -> list[tuple[str, str]]:
    """Picker rows for a sensitivity level, driven by what the device reports.

    The spec fixes the ORDERING and the two endpoints, not names for anything in
    between — so a 3-level device gets Low/Standard/High (the middle name is an
    interpolation, but a harmless one), and any other count falls back to naming
    the endpoints and numbering the rest. Deliberately not hard-coded to three:
    a 5-level device has no spec-blessed wording for levels 1-3, and inventing
    some would be a lie about what the device means.
    """
    count = bounds.maximum - bounds.minimum + 1
    if count == 3:
        labels = ["Low (least sensitive)", "Standard", "High (most sensitive)"]
    else:
        labels = [f"Level {i}" for i in range(bounds.minimum, bounds.maximum + 1)]
        if labels:
            labels[0] += " (least sensitive)"
            labels[-1] += " (most sensitive)"
    return [(str(bounds.minimum + i), label) for i, label in enumerate(labels)]


@dataclass(frozen=True)
class DeviceSetting:
    """One writable configuration attribute, and everything needed to offer it.

    ``key`` is used as BOTH the ConfigUI field id in Devices.xml and the Indigo
    state id, so it must satisfy Indigo's strict state-id rules (ASCII letters
    and digits only, leading letter, no underscores — an underscore raises
    ``LowLevelBadParameterError`` from ``stateListOrDisplayStateIdChanged`` with
    no indication of which key was at fault).
    """

    key: str
    label: str
    cluster: int
    attribute: int
    #: Where the permitted values come from: FromAttribute (the device states
    #: its own limits), StaticRange (the spec fixes them), or EnumValues.
    #: NOT the capability check — that is the device's AttributeList, so a
    #: setting with spec-fixed bounds is still only offered to a unit that
    #: actually implements the attribute.
    bounds: Any
    #: Indigo device types whose Devices.xml declares this setting's field. A
    #: setting is only ever offered on a type listed here. The XML is kept in
    #: step BY HAND, so that correspondence is enforced by a parity test
    #: (tests/test_plugin_module.py) rather than by this declaration alone.
    device_types: frozenset
    unit: str = ""
    #: Builds picker rows from the resolved bounds, for a menu whose LABELS
    #: depend on what the device reported (sensitivity's level count). An
    #: EnumValues bounds carries its own labels and needs nothing here.
    options: Optional[Callable[[Bounds], list[tuple[str, str]]]] = None
    #: For a NULLABLE attribute whose null is a real, meaningful answer (e.g.
    #: StartUpOnOff null = "restore the previous state"): the state value that
    #: records a null reading, the dialog row label shown while the device holds
    #: it, and the state's display string. The value MUST lie outside the
    #: bounds. A null READING is recorded as this value. With ``null_writable``
    #: (#441) it is also the one out-of-bounds value a PLANNED write may carry,
    #: meaning "write null"; ``device_settings.apply_setting`` is the single place
    #: that turns it into a wire ``None`` (and a read-back ``None`` back into it).
    #: Without ``null_writable`` it can never validate into a write. None = this
    #: setting records no null (a null reading is ignored, as before).
    null_state: Optional[int] = None
    null_label: str = ""
    null_ui: str = ""
    #: Null can be CHOSEN and written (#441, extends ADR-0002; #360 could only show it).
    null_writable: bool = False
    #: A numeric ``null_writable`` setting is shown as a menu (``<key>Mode``) plus a
    #: typed value; this is the menu row for "a typed value" (e.g. "A set brightness").
    value_label: str = ""
    #: Display units → wire units and back, for a setting shown in other units than the
    #: device stores (percent for a level, kelvin for mireds). None = identity. Bounds,
    #: dialog values, seeds, planned values, states and log text are ALL display units;
    #: conversion happens only at the wire boundary: ``device_settings.apply_setting`` (the
    #: write and its verification) and a handler turning an attribute report into a state.
    #: ``reading_for_state`` is the inverse of the second, used where a state value must go back
    #: into the readings cache (which holds what the DEVICE said, in wire units).
    to_wire: Optional[Callable[[int], int]] = None
    from_wire: Optional[Callable[[int], int]] = None
    #: The ``(low, high)`` WIRE values the attribute can hold, when it is narrower than the
    #: type. A read-back outside it is not a value at all (never clamped into a plausible one by
    #: ``from_wire``). None = no check.
    wire_range: Optional[tuple] = None

    def resolve_bounds(self, limits: Callable) -> Optional[Bounds]:
        """The permitted values for this setting on one device, or None."""
        return self.bounds.resolve(self.cluster, limits)

    @property
    def has_mode(self) -> bool:
        """True for a NUMERIC setting whose null can be chosen: the dialog gives it a
        ``<key>Mode`` menu ("previous" / "a set value") beside the typed value."""
        return self.null_writable and not self.is_choice

    def wire_value(self, display: Optional[int]) -> Optional[int]:
        """The value to put on the wire for a display value: None for the null
        encoding of a ``null_writable`` setting, else ``to_wire`` (identity by default)."""
        if display is None:
            return None
        if self.null_writable and self.null_state is not None and display == self.null_state:
            return None
        return self.to_wire(display) if self.to_wire is not None else display

    def display_value(self, wire: int) -> int:
        """A wire value in display units (``from_wire``; identity by default)."""
        return self.from_wire(wire) if self.from_wire is not None else wire

    def wire_plausible(self, wire: int) -> bool:
        """Can the attribute hold this wire value? (always True without a ``wire_range``)"""
        return self.wire_range is None or self.wire_range[0] <= wire <= self.wire_range[1]

    def reading_for_state(self, value: Any) -> Any:
        """What the DEVICE reported, for a state value of this setting: ``None`` for the
        null encoding, else the value in wire units. The inverse of what a handler does
        with a report, used where a state value must go back into the readings cache."""
        if self.null_state is not None and _as_state_int(value) == self.null_state:
            return None
        number = _as_state_int(value)
        if number is None or self.to_wire is None:
            return value
        return self.to_wire(number)

    def option_rows(self, bounds: Bounds, current: Any = None) -> Optional[list]:
        """Picker rows, or None when this renders as a numeric field.

        For a ``null_writable`` picker the null row is ALWAYS listed, first (#441):
        choosing it writes null. Otherwise (null can only be shown, #360) one extra row
        stands for it only while the device holds null (``current == null_state``), so
        the seeded value always matches a row without offering a choice that does nothing.
        """
        if self.options is not None:
            rows = self.options(bounds)
        else:
            builder = getattr(self.bounds, "options", None)
            rows = builder(bounds) if builder is not None else None
        if (rows is not None and self.null_state is not None
                and (self.null_writable or _as_state_int(current) == self.null_state)):
            rows = [(str(self.null_state), self.null_label), *rows]
        return rows

    def value_text(self, value: Any, bounds: Optional["Bounds"] = None) -> str:
        """A value as the user should read it in a log line: the option's label
        for a choice ("On", "High (most sensitive)"), the null's display string,
        else value plus unit.

        ``bounds`` (the device's resolved ones) is needed only for a picker whose
        labels are BUILT from what the device reported - sensitivity's level count -
        which a fixed enum cannot name. Without it that falls back to the number.
        """
        number = _as_state_int(value)
        if number is not None and number == self.null_state:
            return self.null_ui
        for known, label in getattr(self.bounds, "values", ()):
            if number is not None and int(known) == number:
                return label
        if number is not None and bounds is not None and self.options is not None:
            for row_id, label in self.options(bounds):
                if row_id == str(number):
                    return label
        return f"{value}{self.unit}"

    def state_entry(self, value: Any) -> dict:
        """The ``updateStatesOnServer`` entry recording *value* for this setting.

        None (a null reading) becomes ``null_state`` with its display string
        when the setting declares one."""
        if value is None and self.null_state is not None:
            value = self.null_state
        entry = {"key": self.key, "value": value}
        if self.null_state is not None and _as_state_int(value) == self.null_state:
            entry["uiValue"] = self.null_ui
        return entry

    @property
    def is_choice(self) -> bool:
        """True when this renders as a picker rather than a numeric field."""
        return self.options is not None or hasattr(self.bounds, "options")

    def describe_range(self, bounds: Bounds) -> str:
        """Human range hint, e.g. ``1-300 seconds``."""
        return f"{bounds.describe()}{self.unit}"


def _as_state_int(value: Any) -> Optional[int]:
    """int(value), or None for None, bools and anything not a whole number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


#: Every writable setting the plugin knows how to offer. See the module
#: docstring for how to add one.
SETTINGS: tuple = (
    DeviceSetting(
        key="holdTime",
        label="Presence Hold Time",
        cluster=CLUSTER_OCCUPANCY_SENSING,
        attribute=ATTR_HOLD_TIME,
        bounds=FromAttribute(ATTR_HOLD_TIME_LIMITS, parse_limits_struct),
        # OccupancySensing only — there is no hold time on a contact sensor.
        device_types=frozenset({"matterMotionSensor"}),
        unit=" seconds",
    ),
    DeviceSetting(
        key="sensitivityLevel",
        label="Sensitivity",
        cluster=CLUSTER_BOOLEAN_STATE_CONFIG,
        attribute=ATTR_CURRENT_SENSITIVITY,
        bounds=FromAttribute(ATTR_SUPPORTED_SENSITIVITY_LEVELS, parse_level_count),
        # The Matter spec pairs 0x0080 with BooleanState (contact); the FP300
        # co-locates it with OccupancySensing (motion) instead — issue #85. Both.
        device_types=frozenset({"matterMotionSensor", "matterContactSensor"}),
        options=sensitivity_options,
    ),
    # --- OnOff's Lighting-feature setting (conformance LT) -------------------
    # Present only on devices implementing the Lighting feature — which is NOT
    # the same as "is a light". Of four plugs on the dev fabric two implement it
    # and two do not, so the AttributeList gate is doing real work here rather
    # than guarding a theoretical case.
    #
    # StartUpOnOff is the ONLY genuine setting on this cluster. OnTime (0x4001)
    # and OffWaitTime (0x4002) are writable and look like siblings, but they are
    # parameters of OnWithTimedOff — declaring one shipped a dialog field that
    # could never work (#197, ADR-0005 (superseded by ADR-0006)). Do not add
    # them back.
    DeviceSetting(
        key="startUpOnOff",
        label="After a power cut",
        cluster=CLUSTER_ON_OFF,
        attribute=ATTR_START_UP_ON_OFF,
        # StartUpOnOffEnum: spec-fixed values, spec-fixed meanings. The spec
        # also allows null ("restore the previous state") — the usual factory
        # default. Null is RECORDED as 255 (the wire encoding of a null enum8),
        # because Indigo's state default of 0 is itself a valid value ("Off") and
        # would otherwise be shown for it. Since #441 it can also be WRITTEN:
        # null_writable makes 255 a legal planned value, and apply_setting turns
        # it into a wire null (#360 could only show it).
        bounds=EnumValues(((0, "Off"), (1, "On"), (2, "Toggle (opposite of before)"))),
        null_state=255,
        null_label="Previous state",
        null_ui="previous state",
        null_writable=True,
        # Dimmers carry the same cluster with the same attribute (#360), so the
        # one declaration serves all three Lighting-capable types.
        device_types=frozenset({"matterRelay", "matterDimmer", "matterColorDimmer"}),
    ),
    # --- Lighting power-restore companions of StartUpOnOff (#441) -------------
    # Both are nullable (null = "restore the previous value") and null is writable
    # (null_writable). Their dialog is a Mode menu ("previous" / "a set value") plus a
    # typed value; STATES, bounds and log text are in display units (percent, kelvin) and
    # the conversion to the wire happens only in apply_setting and in the handler.
    DeviceSetting(
        key="startUpCurrentLevel",
        label="Brightness after a power cut",
        cluster=CLUSTER_LEVEL_CONTROL,
        attribute=ATTR_START_UP_CURRENT_LEVEL,
        # Spec: 1..254 (0 = "minimum level", which we never write and read as 1%).
        bounds=StaticRange(1, 100),
        device_types=frozenset({"matterDimmer", "matterColorDimmer"}),
        unit="%",
        # 255 is outside 1..100 and is the wire encoding of a null uint8.
        null_state=255,
        null_label="Previous brightness",
        null_ui="previous brightness",
        null_writable=True,
        value_label="A set brightness",
        to_wire=pct_to_wire_level,
        from_wire=wire_level_to_pct,
        wire_range=(0, 254),    # 0 = the spec's "minimum level"; 255 is null (never a numeric reading)
    ),
    DeviceSetting(
        key="startUpColorTemperature",
        label="White temperature after a power cut",
        cluster=CLUSTER_COLOR_CONTROL,
        attribute=ATTR_START_UP_COLOR_TEMPERATURE_MIREDS,
        # The DEVICE's own physical mired limits, converted inward to kelvin. Not the
        # learned export-side bounds (ct_bounds): this is the inbound setting.
        bounds=KelvinFromMiredLimits(ATTR_COLOR_TEMP_PHYSICAL_MIN_MIREDS,
                                     ATTR_COLOR_TEMP_PHYSICAL_MAX_MIREDS),
        device_types=frozenset({"matterColorDimmer"}),
        unit=" K",
        # 65535 is the wire encoding of a null uint16 and lies above any real lamp's kelvin range.
        null_state=65535,
        null_label="Previous white temperature",
        null_ui="previous white temperature",
        null_writable=True,
        value_label="A set white temperature",
        to_wire=kelvin_to_mireds,
        from_wire=mireds_to_kelvin,
        wire_range=(1, 65279),  # uint16 mireds, 0xFEFF at most; 0 is no colour temperature
    ),
    # --- DoorLock settings (issue #368) --------------------------------------
    # Ranges: see the DoorLock block above.
    DeviceSetting(
        key="autoRelockTime",
        label="Auto-relock time",
        cluster=CLUSTER_DOOR_LOCK,
        attribute=ATTR_AUTO_RELOCK_TIME,
        # The spec sets no limit (uint32); the one-day cap on what a user may ENTER is
        # ours, by choice. A separate guard (DeviceSync.apply_states) refuses to store
        # any reading past 2**31-1 in a state, because an Indigo Integer state feeds
        # SQL Logger's INT4 column, which overflows and silently stops that device's
        # history. A lock already holding more than a day keeps it unless changed.
        bounds=StaticRange(0, 86400),
        device_types=frozenset({"matterLock"}),
        unit=" seconds",
    ),
    DeviceSetting(
        key="wrongCodeEntryLimit",
        label="Wrong-code attempt limit",
        cluster=CLUSTER_DOOR_LOCK,
        attribute=ATTR_WRONG_CODE_ENTRY_LIMIT,
        bounds=StaticRange(1, 255),
        device_types=frozenset({"matterLock"}),
        unit=" attempts",
    ),
    DeviceSetting(
        key="userCodeTemporaryDisableTime",
        label="Lockout time after wrong codes",
        cluster=CLUSTER_DOOR_LOCK,
        attribute=ATTR_USER_CODE_TEMPORARY_DISABLE_TIME,
        bounds=StaticRange(1, 255),
        device_types=frozenset({"matterLock"}),
        unit=" seconds",
    ),
)


def settings_for_type(device_type_id: str) -> list:
    """Every setting declared for an Indigo device TYPE.

    Type-level, so it says what the XML has fields for — not what a particular
    unit implements. That question is answered by the device's own
    AttributeList, in the plugin's Indigo-facing layer — the ConfigUI callbacks
    for whether a setting is offered, and ``getDeviceStateList`` for whether its
    state exists — those being the only places that can look a node up.
    """
    return [s for s in SETTINGS if device_type_id in s.device_types]


def implements(attribute_list: Any, attribute: int) -> Optional[bool]:
    """Does a device implement *attribute*, per its own AttributeList?

    Returns True/False when the list is readable, and **None when it is
    unknown** — an unreconciled node, or a cluster whose AttributeList was not
    captured.

    None is not False. But there is deliberately **no single policy for what
    None means** — read the consumer, do not assume:

    * ``device_settings.unimplemented_states`` keeps the state (withdrawing one
      breaks triggers bound to it, so it needs a positive NO).
    * ``device_settings.offered_settings`` still WITHHOLDS a spec-bounded
      setting on None, because those bounds resolve unconditionally and
      "unknown" would otherwise mean "offer it to everything".

    Assuming the first policy held everywhere is exactly how the #192 eviction
    path came to claim it could never hide a setting.
    """
    if not isinstance(attribute_list, (list, tuple, set, frozenset)):
        return None
    ids = set()
    for entry in attribute_list:
        try:
            ids.add(int(entry))
        except (TypeError, ValueError):
            # A list we could only partly read cannot support a confident NO.
            # Claiming absence from data we know we failed to parse is worse
            # than admitting we do not know.
            return None
    if not ids:
        return None
    return int(attribute) in ids


def coerce_value(setting: DeviceSetting, raw: Any, bounds: Bounds) -> tuple[Optional[int], str]:
    """Validate a user-entered value against the DEVICE's own bounds.

    Returns ``(value, "")`` when it is safe to send, or ``(None, reason)`` when
    it is not — the reason being UI-ready text naming the real range.

    Rejecting here matters beyond tidiness: spec §1.8.6.1 says a device *shall*
    answer an unsupported sensitivity with CONSTRAINT_ERROR, so an out-of-range
    write is a round trip to a sleepy device to be told what the limits
    attribute already said.
    """
    text = str(raw).strip()
    if not text:
        return None, f"Enter a value for {setting.label}."
    try:
        value = int(text)
    except (TypeError, ValueError):
        return None, f"{setting.label} must be a whole number."
    if setting.null_writable and setting.null_state is not None and value == setting.null_state:
        return value, ""  # the one out-of-bounds value allowed: "write null" (#441)
    if not bounds.contains(value):
        return None, (f"{setting.label} must be between "
                      f"{bounds.minimum} and {bounds.maximum}{setting.unit}.")
    return value, ""


def is_null_intent(setting: DeviceSetting, intended: Any) -> bool:
    """Is *intended* the "write null" value of a ``null_writable`` setting (#441)?"""
    # getattr: a duck-typed setting (a test double with only a label) has no null at all.
    null_state = getattr(setting, "null_state", None)
    return (bool(getattr(setting, "null_writable", False)) and null_state is not None
            and not isinstance(intended, bool) and intended == null_state)


def held_text(setting: DeviceSetting, actual: int, intended: int, bounds: Optional[Bounds],
              *, landed: Optional[bool] = None, wire_note: str = "") -> str:
    """What the device holds, for "still reports ...". When the display coincides with what was
    asked for but the wire value does not (``landed`` is False), say so rather than contradict
    ourselves with "still reports 100% after being asked for 100%"."""
    text = setting.value_text(actual, bounds)
    if landed is False and actual == intended and wire_note:
        text = f"{text} (a slightly different value: {wire_note})"
    return text


def verify_write(setting: DeviceSetting, intended: int, read_back: Any,
                 bounds: Optional[Bounds] = None, *, landed: Optional[bool] = None,
                 wire_note: str = "") -> tuple[bool, str]:
    """Did the write actually land? The single implementation of rule 1.

    Everything here is in DISPLAY units: ``device_settings.apply_setting`` converts
    the wire read-back first (see there), so a lossy round trip such as
    kelvin → mireds → kelvin cannot make a landed write look like a mismatch.

    A device that ACKs a write and silently ignores it is not a hypothetical:
    Aqara firmware does exactly this. So the ACK is worth nothing on its own and
    success is defined as "a subsequent read returns the value we asked for".
    A mismatch is reported as a FAILURE, never as success.

    An unreadable read-back is also a failure. It genuinely might be a healthy
    write whose verification timed out on a sleepy device — but reporting an
    unproven write as success is the one outcome that makes the check pointless,
    and the wording says which case the user is in.

    A read-back of ``None`` is the device answering with a null, which for a
    nullable attribute means it holds no value. Against a numeric intent that is
    a definite failure, not an unproven one. Against the NULL intent of a
    ``null_writable`` setting (``intended == null_state``, #441) it is the one
    and only SUCCESS, and a numeric read-back is the failure.

    ``landed`` is the caller's verdict from the WIRE comparison (``apply_setting``): True when
    the wire read-back equals the wire value sent, False when it is a different number, None
    when there was no number to compare (or a legacy caller). ``False`` is a failure even when
    the display units coincide (a value one wire step off, 128 for 127, displays as the same 50%).
    A bool is never a value.
    """
    if read_back is NO_ANSWER:
        return False, (f"{setting.label} could not be confirmed — the device did not answer "
                       f"the read-back. The setting may or may not have been applied.")
    null_intent = is_null_intent(setting, intended)
    if read_back is None:
        return (True, "") if null_intent else (False, _null_read_back_text(setting, intended, bounds))
    try:
        if isinstance(read_back, bool):
            raise TypeError("a bool is not a value")
        actual = int(read_back)
    except (TypeError, ValueError, OverflowError):
        return False, (f"{setting.label} could not be confirmed — the device answered the "
                       f"read-back with {read_back!r}, which is not a value.")
    if null_intent:
        return False, (f"{setting.label} was NOT applied — the device still reports "
                       f"{setting.value_text(actual, bounds)} after being asked for "
                       f"{setting.null_ui}. Not every device (or matter-server version) accepts "
                       f"a write of no value.")
    if actual != intended or landed is False:
        return False, (f"{setting.label} was NOT applied — the device still reports "
                       f"{held_text(setting, actual, intended, bounds, landed=landed, wire_note=wire_note)} "
                       f"after being asked for "
                       f"{setting.value_text(intended, bounds)}. "
                       f"Some firmware acknowledges a write and ignores it.")
    return True, ""


def _null_read_back_text(setting: DeviceSetting, intended: int, bounds: Optional[Bounds]) -> str:
    """Why a NUMERIC write whose read-back is null (``None``) failed."""
    if setting.null_state is not None:
        # For a setting whose null is a real answer, null is what the device holds.
        return (f"{setting.label} was NOT applied — the device still reports "
                f"{setting.null_ui} after being asked for {setting.value_text(intended, bounds)}.")
    return (f"{setting.label} was NOT applied — the device answered the read-back "
            f"with no value (null) after being asked for {setting.value_text(intended, bounds)}.")
