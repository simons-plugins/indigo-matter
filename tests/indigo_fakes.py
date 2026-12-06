"""Stateful fake Indigo devices/device-command-namespace for INBOUND tests.

Used by the inbound suites (test_device_sync.py, test_generic_switch.py,
test_power_source.py, test_integration.py and the other modules that import
``FakeDev``/``FakeDevices``; ``grep -l indigo_fakes tests`` lists them all) to
stand in for ``indigo.devices``/``indigo.device`` when exercising device_sync's
reconciliation and event-routing paths without a live Indigo server.

These fakes are deliberately STATEFUL — a ``states`` dict that mutates on
``updateStatesOnServer``, ``stateListOrDisplayStateIdChanged`` call counting,
``replaceOnServer`` failure/rollback semantics, and a real device-group model
(see ``FakeDeviceFactory``, per ADR-0009) — because the inbound code under
test reads state back and branches on it (e.g. "was the rebuild hook called
exactly once?", "did a failed replace roll the name back?").

Do NOT merge these with fakes.py's ``FakeIndigoDevice``/``FakeIndigoDevices``.
Those are EXPORT-side static attribute holders for a different direction of
data flow and are deliberately simpler; conflating the two families would
either weaken this stateful suite or drag unwanted state-machine behaviour
into the export-side one. Keep them in separate modules.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

# Real Indigo auto-derives these built-in states from Supports* props, both at
# device CREATION and at any later pluginProps replace. FakeDev seeds them in
# both places so handler update guards (e.g. ElectricalPowerHandler's
# `"curEnergyLevel" not in indigo_dev.states`) behave like the real server —
# issue #79's priming/live-routing tests need this true immediately after
# creation, not only after a reconcile-triggered replacePluginPropsOnServer.
_SUPPORTS_TO_STATE = {
    "SupportsPowerMeter": "curEnergyLevel",
    "SupportsEnergyMeter": "accumEnergyTotal",
    "SupportsBatteryLevel": "batteryLevel",
    "SupportsSensorValue": "sensorValue",
}

# Devices.xml declares these as plain custom states (no Supports* prop gates
# them) — real Indigo instantiates a device's declared <States> at CREATION
# regardless of props, unlike the Supports*-driven built-ins above. Only
# BooleanStateConfigHandler's guard (issue #85 — "sensitivityLevel" not in
# indigo_dev.states) needs this modelled; matterLock's lockState needs no
# guard (door_lock.py writes it unconditionally) so it needs no seeding here.
# (the DoorLock SETTING states are guarded, and are seeded below).
_STATIC_DEVICE_TYPE_STATES = {
    # Mirrors the <States> each type declares in Devices.xml — real Indigo
    # creates a device with every declared state present, and the handlers'
    # "is this state on this device?" guards depend on that being true.
    "matterMotionSensor": {"sensitivityLevel", "holdTime"},
    "matterContactSensor": {"sensitivityLevel"},
    "matterRelay": {"startUpOnOff"},
    # issue #368 — the three DoorLock settings' states, as Devices.xml declares them.
    "matterLock": {"autoRelockTime", "wrongCodeEntryLimit", "userCodeTemporaryDisableTime"},
    "matterDimmer": {"startUpOnOff", "startUpCurrentLevel"},       # issues #360, #441
    "matterColorDimmer": {"startUpOnOff", "startUpCurrentLevel", "startUpColorTemperature"},
    # issue #204 / ADR-0008 — declared unconditionally in Devices.xml (no
    # Supports* prop gates any of them), same custom-type discipline as
    # matterEnergyMeter/matterUnknown's `reachable`. curEnergyLevel/
    # accumEnergyTotal joined the list once ep-0 energy attribution shipped
    # (issue #204's final stage) — same ids matterEnergyMeter already
    # declares, also unconditionally. threadRole/threadNeighbourCount/
    # threadLinkRssi/threadHealth joined the same way once #334 shipped —
    # written only for Thread nodes, blank (this default) on Wi-Fi ones.
    "matterNode": {"nodeLabel", "softwareVersion", "batteryLevel", "reachable",
                   "curEnergyLevel", "accumEnergyTotal",
                   "threadRole", "threadNeighbourCount", "threadLinkRssi", "threadHealth"},
}


# --- strict state declarations (issue #391) --------------------------------------------
#
# Real Indigo REJECTS a write to a state the device type does not declare, so a typo'd
# state id, or one added in code but not in Devices.xml, fails only on a live server.
# ``FakeDev.strict_states`` (OFF by default) makes the stand-in refuse such a write too.
# A test module opts in with ``pytestmark = pytest.mark.usefixtures("strict_device_states")``.
#
# What counts as declared for a device (and nothing else does: a state the device merely
# HOLDS, whether seeded by a test, by this module's own hand-kept lists, or set later with
# ``dev.states[...] = ...``, is not thereby declared):
#   1. the ``<State id=...>`` entries of its type in the REAL Devices.xml;
#   2. the states Indigo gives a device natively by its ``type`` attribute (below), the
#      sensor ones only while their Supports* prop is set;
#   3. the Supports*-derived built-ins (``_SUPPORTS_TO_STATE``) and colour states, while
#      their prop is set; the built-ins stay writable once derived (Indigo caches them at
#      creation), which is the only way a held state counts.
# Every hand-kept seed (``_STATIC_DEVICE_TYPE_STATES``, ``_SETTINGS_ERROR_TYPES``) and every
# ``initial_states`` key is checked against that at construction, so a state removed from
# Devices.xml fails loudly instead of being quietly re-seeded.
#
# NOT modelled: the plugin's ``getDeviceStateList`` filter, which REMOVES a declared state
# from a unit whose AttributeList says it lacks the attribute. A write to such a removed
# state is rejected by real Indigo but accepted here. The filter never ADDS a state, so
# there is nothing to model on that side. Also unmodelled: the exact exception type real
# Indigo raises (unverified; ValueError here), whether a batch write that contains one
# bad key applies the good ones first (here none is applied), and the thermostat extras
# (``humidityInput1`` and friends are allowed on a thermostat with zero humidity inputs,
# where Indigo would not have them).
_DEVICES_XML = (Path(__file__).resolve().parent.parent / "indigo-matter.indigoPlugin" / "Contents"
                / "Server Plugin" / "Devices.xml")

#: Built-in states per Indigo device ``type`` attribute (not in Devices.xml).
_NATIVE_STATES = {
    "relay": {"onOffState"},
    "dimmer": {"onOffState", "brightnessLevel"},
    "sensor": set(),            # onOffState / sensorValue: see _NATIVE_STATES_BY_PROP
    "thermostat": {"temperatureInput1", "temperatureInputsAll", "humidityInput1", "humidityInputsAll",
                   "setpointHeat", "setpointCool", "hvacOperationMode", "hvacFanMode",
                   "hvacHeaterIsOn", "hvacCoolerIsOn", "hvacFanIsOn"},
    "custom": set(),
}

#: Built-in states a sensor has only while its Supports* prop is set.
_SENSOR_STATES_BY_PROP = {
    "SupportsOnState": {"onOffState"},
    "SupportsSensorValue": {"sensorValue"},
}

#: Built-in states Indigo adds to a device when a Supports* prop is set (colour dimmers).
_COLOR_STATES_BY_PROP = {
    "SupportsColor": {"redLevel", "greenLevel", "blueLevel"},
    "SupportsRGB": {"redLevel", "greenLevel", "blueLevel"},
    "SupportsWhite": {"whiteLevel"},
    "SupportsWhiteTemperature": {"whiteTemperature"},
}

_DECLARED_CACHE: dict = {}


def declared_state_ids(device_type_id):
    """``(indigo type attribute, declared state ids)`` of a Devices.xml device, or ``None``."""
    if not _DECLARED_CACHE:
        for device in ET.parse(_DEVICES_XML).getroot().iter("Device"):
            ids = {st.get("id") for st in device.findall("./States/State")}
            _DECLARED_CACHE[device.get("id")] = (device.get("type"), ids)
    return _DECLARED_CACHE.get(device_type_id)


def allowed_state_ids(device_type_id, props):
    """Every state id a device of this type and these props may be written, or ``None`` for
    a type that is not in Devices.xml. ``.ui`` display keys are handled by the caller."""
    declared = declared_state_ids(device_type_id)
    if declared is None:
        return None
    kind, ids = declared
    allowed = set(ids) | _NATIVE_STATES.get(kind, set())
    by_prop = [_COLOR_STATES_BY_PROP, {k: {v} for k, v in _SUPPORTS_TO_STATE.items()}]
    if kind == "sensor":
        by_prop.append(_SENSOR_STATES_BY_PROP)
    for table in by_prop:
        for prop, state_ids in table.items():
            if props.get(prop):
                allowed |= state_ids
    return allowed


def undeclared_keys(device_type_id, props, keys, derived=()):
    """The ``keys`` not writable on this device; ``X.ui`` is only exempt when ``X`` is allowed.

    ``derived``: built-ins Indigo derived from Supports* props at creation (cached)."""
    allowed = allowed_state_ids(device_type_id, props)
    if allowed is None:
        return list(keys)
    allowed |= set(derived)
    return [k for k in keys if not (k in allowed or (k.endswith(".ui") and k[:-3] in allowed))]


#: Device types whose Devices.xml declares the String state ``settingsError`` (#388).
_SETTINGS_ERROR_TYPES = {"matterRelay", "matterDimmer", "matterColorDimmer", "matterMotionSensor",
                         "matterContactSensor", "matterLock"}


class FakeDev:
    #: Opt-in (#391): refuse a state write the device type does not declare. Switched on by
    #: the ``strict_device_states`` fixture, never by default.
    strict_states = False
    #: Every refused write while strict, so a test cannot pass by swallowing the error
    #: (device_sync logs a refused single-key write and carries on). The fixture asserts it
    #: is empty at teardown; a test that provokes one on purpose clears it.
    strict_violations: list = []

    def __init__(self, dev_id, name, device_type_id, props, initial_states=None):
        self.id = dev_id
        self.name = name
        self.deviceTypeId = device_type_id
        self.pluginProps = props
        self.states = {}
        # Built-ins Indigo derived from Supports* props at CREATION or props replace. Real
        # Indigo caches them, so they stay writable after the prop is later dropped
        # (a pre-#56 device rewound by a test); this is the ONLY thing a device "holds" that
        # counts as declared.
        self._derived: set = set()
        for prop_key, state_key in _SUPPORTS_TO_STATE.items():
            if props.get(prop_key):
                self.states[state_key] = 0  # Indigo-style initial value
                self._derived.add(state_key)
        for state_key in _STATIC_DEVICE_TYPE_STATES.get(device_type_id, ()):
            self.states.setdefault(state_key, 0)
        # String states start empty in real Indigo (not 0). #388: every type that
        # carries settings declares settingsError.
        if device_type_id in _SETTINGS_ERROR_TYPES:
            self.states.setdefault("settingsError", "")
        # Callers that need states Devices.xml wouldn't auto-derive here (e.g.
        # matterButton's lastButtonEvent/pressCount) seed them explicitly.
        self.states.update(dict(initial_states or {}))
        if FakeDev.strict_states:
            self._check_seeds(props, dict(initial_states or {}))
        self.error = None
        self.errorState = ""
        self.single_key_calls = []
        self.folderId = 0
        # See replaceOnServer: fail_replace models real Indigo's discard-on-
        # failure semantics; _name_on_server is the last name Indigo accepted.
        self.fail_replace = False
        self._name_on_server = name
        # Issue #190: how many times Indigo was asked to rebuild this device's
        # state list. The question the tests care about is WHEN that is asked
        # for, not what Indigo does next, so the fake only counts.
        self.state_list_rebuilds = 0
        # Real Indigo derives the list display from Supports* props at CREATION
        # and caches it (issue #56) — approximate the precedence rule verified
        # live on jarvis: a True Supports* wins; with BOTH explicitly False the
        # Devices.xml UiDisplayStateId applies ("uiDisplayState" stands in for
        # it here). Deliberately do NOT re-derive in replacePluginPropsOnServer
        # below (models the pessimistic cached case the warn path exists for).
        if props.get("SupportsSensorValue"):
            self.displayStateId = "sensorValue"
        elif "SupportsOnState" in props and not props.get("SupportsOnState"):
            self.displayStateId = "uiDisplayState"
        else:
            self.displayStateId = "onOffState"

    @property
    def onState(self):  # noqa: N802
        """Real Indigo's relay/dimmer ``onState`` is ``states["onOffState"]``.
        AttributeError when the state does not exist, like a device type
        without one (issue #367: the handlers' Toggle reads this)."""
        try:
            return self.states["onOffState"]
        except KeyError:
            raise AttributeError("onState") from None

    @onState.setter
    def onState(self, value):  # noqa: N802
        self.states["onOffState"] = value

    def updateStatesOnServer(self, kvlist):
        # Real Indigo clears a device's error state on a state write unless told
        # not to (the documented ``updateStateOnServer(key, value, clearErrorState)``
        # defaults to True; the batch form is not documented as taking that
        # argument, so the fake models the default and offers no way to opt out -
        # a write that must NOT clear the error has to use the single-key call).
        # A per-item ``clearErrorState`` is IGNORED and the flag is ALWAYS cleared: measured on
        # Indigo 2026.1 (see device_sync._write_keeping_error), pinned in test_fake_strict_states.
        self._check_declared([kv["key"] for kv in kvlist])
        for kv in kvlist:
            self._write_state(kv["key"], kv["value"], kv.get("uiValue"))
        self.error = None
        self.errorState = ""

    # The REAL signature, read live from Indigo 2026.1 on 2026-11-26 with
    # ``indigo.Device.updateStateOnServer.__doc__``:
    #   updateStateOnServer(key, value [, decimalPlaces=-1 [, triggerEvents=True
    #                       [, clearErrorState=True [, uiValue=None]]]])
    # The third POSITIONAL is decimalPlaces - not clearErrorState. A version of this fake
    # that put clearErrorState third hid a bug where every "keep the error" write
    # cleared it. Do not reorder; tests/test_fake_signature.py pins it.
    def updateStateOnServer(self, key, value, decimalPlaces=-1, triggerEvents=True,
                            clearErrorState=True, uiValue=None):
        """Records every call's arguments (as the real parameters) for tests to assert."""
        self.single_key_calls.append({
            "key": key, "value": value, "clearErrorState": clearErrorState, "uiValue": uiValue,
            "decimalPlaces": decimalPlaces, "triggerEvents": triggerEvents})
        self._check_declared([key])
        self._write_state(key, value, uiValue)
        if clearErrorState:
            self.error = None
            self.errorState = ""

    def _check_seeds(self, props, initial_states):
        """Strict mode: every seeded state (hand-kept lists and ``initial_states``) must be one
        the type declares, so the lists cannot hide a state removed from Devices.xml."""
        if declared_state_ids(self.deviceTypeId) is None:
            return                  # reported on the first write, as before
        bad = undeclared_keys(self.deviceTypeId, props, self.states, self._derived)
        if bad:
            raise ValueError(f"{self.name}: seeded state(s) {bad} are not declared for "
                             f"{self.deviceTypeId!r} in Devices.xml (stale seed list or initial_states?)")

    def _check_declared(self, keys):
        if not FakeDev.strict_states:
            return
        if declared_state_ids(self.deviceTypeId) is None:
            problem = f"device type {self.deviceTypeId!r} is not in Devices.xml"
        else:
            undeclared = undeclared_keys(self.deviceTypeId, self.pluginProps, keys, self._derived)
            if not undeclared:
                return
            problem = f"state(s) {undeclared} are not declared for {self.deviceTypeId!r} in Devices.xml"
        FakeDev.strict_violations.append((self.name, problem))
        raise ValueError(f"{self.name}: {problem}")

    def _write_state(self, key, value, ui_value):
        """The display-text (``key.ui``) behaviour MEASURED on Indigo 2026.1 (issue #397).

        Measured: ``uiValue=""`` removes ``.ui`` in every case tried (Bool, String, native
        energy, custom Number; single-key and batch). With no uiValue: ``sensorValue`` always
        removes it, even for the same value; a native or custom energy state (``curEnergyLevel``,
        ``accumEnergyTotal``) KEEPS it for the same value and removes it for a different one;
        Bool ``onOffState`` keeps it even when the value changes; a String keeps it for the same
        value. NOT measured, modelled as removal on a changed non-bool numeric value and as
        kept otherwise: ``temperatureInput1``, a String written with a changed value, ``""`` on
        ``sensorValue``. Do not widen this into a type rule: the cells above are the evidence.
        ASSUMED, not measured: "the same value" is plain numeric equality (int 0 and float 0.0 are
        the same, as in production's ``_write_changes_nothing``); a bool is never the same as a number.
        """
        held = self.states.get(key)
        self.states[key] = value
        ui_key = f"{key}.ui"
        if ui_value == "":
            self.states.pop(ui_key, None)
        elif ui_value is not None:
            self.states[ui_key] = ui_value
        elif key == "sensorValue":
            self.states.pop(ui_key, None)
        elif (isinstance(value, (int, float)) and not isinstance(value, bool)
              and not (not isinstance(held, bool) and held == value)):
            self.states.pop(ui_key, None)

    def stateListOrDisplayStateIdChanged(self):
        self.state_list_rebuilds += 1
        # Opt-in per test: set ``declared_on_refresh`` to the states a refresh adds (at
        # Indigo's Integer default 0), as the real refresh does for a fielded device.
        for key in getattr(self, "declared_on_refresh", ()):
            self.states.setdefault(key, 0)

    def setErrorStateOnServer(self, value):
        self.error = value
        self.errorState = value

    def replaceOnServer(self):
        # Real Indigo persists the in-memory edits (name etc.). Production
        # writes dev.name BEFORE calling this, and real Indigo discards the
        # in-memory edit on failure — so a failing fake must roll the name
        # back, or later passes vote on a name Indigo never had (issue #204
        # verification round). Set fail_replace=True to model failure; do NOT
        # override this method with a bare raiser.
        if self.fail_replace:
            self.name = self._name_on_server
            raise ValueError("replaceOnServer refused (fail_replace)")
        self.replaced = True
        self._name_on_server = self.name

    def replacePluginPropsOnServer(self, new_props):
        # Real Indigo updates pluginProps and rebuilds device states from Supports*
        # entries.  The fake merges the new props and, for each Supports* key that
        # transitions to True, seeds the corresponding state so handler guards pass.
        self.pluginProps = dict(new_props)
        self.replaced_props = True
        # Simulate Indigo auto-creating states for Supports* props.
        for prop_key, state_key in _SUPPORTS_TO_STATE.items():
            if new_props.get(prop_key):
                self._derived.add(state_key)
                if state_key not in self.states:
                    self.states[state_key] = 0  # Indigo-style initial value


class FakeFolder:
    def __init__(self, folder_id, name):
        self.id = folder_id
        self.name = name


class FakeFolderFactory:
    """Stands in for ``indigo.devices.folder`` (the folder command namespace)."""

    def __init__(self, devices):
        self.devices = devices

    def create(self, name):
        return self.devices.add_folder(name)


class FakeDevices:
    def __init__(self):
        self._by_id = {}
        self._counter = 1000
        self._folders = {}
        self._folder_counter = 0

    def next_id(self):
        self._counter += 1
        return self._counter

    def add(self, dev):
        self._by_id[dev.id] = dev

    def add_folder(self, name):
        self._folder_counter += 1
        folder = FakeFolder(self._folder_counter, name)
        self._folders[folder.id] = folder
        return folder

    @property
    def folders(self):
        return list(self._folders.values())

    def __iter__(self):
        return iter(list(self._by_id.values()))

    def __getitem__(self, dev_id):
        return self._by_id[dev_id]

    def iter(self, _filter=None):
        # Real Indigo EXCLUDES unconfigured devices from iter("self") — that
        # exclusion is the whole mechanism of issue #62, so the fake has to
        # model it or a test for the stray warning would pass vacuously.
        # Plain iteration (__iter__) stays unfiltered, like the real
        # `indigo.devices`, which is the only place a stray is still visible.
        return [dev for dev in self._by_id.values() if getattr(dev, "configured", True)]


class FakeDeviceFactory:
    """Stands in for the ``indigo.device`` command namespace.

    Since issue #204 stage 2 this carries a REAL device-group model rather than
    recording calls, and since ADR-0009 that model is the one the CONTROLLED
    EXPERIMENT on jarvis (2026-08-12) established rather than the one the docs
    imply:

    * Indigo orders a group's members by device AGE (creation order), and the
      OLDEST member is the root — ``getGroupList``'s first element, identical
      whichever member is asked.
    * ``groupWithDevice(a, b)`` and ``groupWithDevice(b, a)`` produce the
      SAME group. **The argument order does nothing.** A fake that honoured
      arg order would let a plugin that (wrongly) depends on it pass.
    * ``indigo.device.delete`` REFUSES to delete the root of a non-empty
      group — whichever device that turns out to be, which is what makes
      ``delete_node``'s dissolve-first shape load-bearing rather than
      decorative.
    """

    def __init__(self, devices):
        self.devices = devices
        self.created = []
        #: dev_id → the group's member list, SHARED by every member, ordered
        #: OLDEST FIRST; [0] is therefore the root. Absent means ungrouped.
        self.groups = {}
        #: (dev_1, dev_2) per groupWithDevice call — the idempotence assertion
        #: is "a second reconcile pass adds none of these". The order inside
        #: the tuple is what the plugin passed and means nothing to Indigo.
        self.group_calls = []
        self.ungroup_calls = []

    @staticmethod
    def _id_of(dev_or_id):
        return dev_or_id.id if hasattr(dev_or_id, "id") else int(dev_or_id)

    def _age_of(self, dev_id):
        """Creation sequence of a device — lower is older.

        ``FakeDevices.next_id`` is a monotonic counter, so an id IS its
        creation rank for every device these tests make; devices built by hand
        with an explicit id (the orphan/ghost fixtures) sort by that id, which
        is all the ordering they need.
        """
        return dev_id

    def create(self, protocol=None, deviceTypeId="", name="", props=None, folder=0, **kwargs):
        dev = FakeDev(self.devices.next_id(), name, deviceTypeId, dict(props or {}))
        if isinstance(folder, int) and folder:
            dev.folderId = folder
        self.devices.add(dev)
        self.created.append(dev)
        return dev

    def delete(self, dev):
        dev_id = self._id_of(dev)
        members = self.groups.get(dev_id)
        if members and len(members) > 1 and members[0] == dev_id:
            raise ValueError(
                "cannot delete device %s: it is the root of a non-empty device group" % dev_id)
        self._drop_from_group(dev_id)
        self.devices._by_id.pop(dev_id, None)

    def moveToFolder(self, dev_or_id, value=None):
        dev = dev_or_id if hasattr(dev_or_id, "folderId") else self.devices[dev_or_id]
        dev.folderId = value

    # -- the device-group model -----------------------------------------
    def getGroupList(self, dev_or_id):
        dev_id = self._id_of(dev_or_id)
        if dev_id not in self.devices._by_id:
            # Real Indigo cannot answer for an id that is not a device, and the
            # plugin's index CAN carry one: plugin.deviceDeleted only prunes
            # matterNode ids, so a hand-deleted endpoint device leaves a dead
            # id behind (issue #204 review, fix D). Without this tooth the
            # grouping sweep looks harmless against a fake that answers anyway.
            raise ValueError("device %s does not exist" % dev_id)
        members = self.groups.get(dev_id)
        # An ungrouped device answers with just itself — the plugin tolerates an
        # empty list too (both shapes are undocumented; see _ensure_grouped).
        return list(members) if members else [dev_id]

    def groupWithDevice(self, dev_1, dev_2):
        """The experiment's semantics: the two devices' groups are UNIONED and
        the result is ordered by device age, oldest first.

        ``groupWithDevice(motion, node)`` and ``groupWithDevice(node, motion)``
        returned byte-identical member lists on the live rig, and adding a
        third device to an existing pair left the root untouched — so this
        models a symmetric union with an age sort and no notion of a joiner.

        What is and isn't experiment-backed, honestly: SINGLETON+SINGLETON
        (both argument orders) and SINGLETON-JOINS-EXISTING-GROUP (the
        experiment's third line) are what the live rig actually exercised.
        A general GROUP+GROUP union — two already-multi-member groups
        merged in one call — is EXTRAPOLATED from those, never run on
        jarvis. Production's own guard (`_ensure_grouped`'s family check
        only ever passes a SINGLETON node device as one side) means only
        the backed directions are exercised today; this fake unions
        unconditionally because nothing here currently calls it any other
        way. Anyone relaxing that guard to call this with two genuine
        multi-member groups must extend the live experiment first, not
        just trust this model to still be right.
        """
        first, second = self._id_of(dev_1), self._id_of(dev_2)
        self.group_calls.append((first, second))
        members = set(self.groups.get(first) or [first])
        members |= set(self.groups.get(second) or [second])
        ordered = sorted(members, key=self._age_of)
        for member in ordered:
            self.groups[member] = ordered

    def ungroupDevice(self, dev_or_id):
        dev_id = self._id_of(dev_or_id)
        self.ungroup_calls.append(dev_id)
        self._drop_from_group(dev_id)

    def _drop_from_group(self, dev_id):
        members = self.groups.pop(dev_id, None)
        if not members:
            return
        remaining = [member for member in members if member != dev_id]
        for member in remaining:
            # A group of one is no group at all.
            if len(remaining) > 1:
                self.groups[member] = remaining
            else:
                self.groups.pop(member, None)
