---
parent: Decisions
nav_order: 22
title: "ADR-0022: A null measurement or lock reading keeps its value and shows \"unknown\""

status: "proposed"
date: 2026-12-02
decision-makers: solo (Simon)
consulted: none
informed: none
---
# ADR-0022: A null measurement or lock reading keeps its value and shows "unknown"

## Context and Problem Statement

Since #374 a null attribute value is dropped by `DeviceSync._drop_null`: the state keeps its last value
and one INFO line per run says so. For a measurement or a lock that leaves the device list showing the
last reading as if it were current (issue #397, item 2): a temperature sensor that stopped reporting a
value looks fine, and a lock that reports no state looks locked.

## Decision Drivers

* Triggers and conditions must keep seeing the stored value (a null is not a reading, and inventing one
  would be worse, per #374).
* The display must stop vouching for a value the device no longer reports.
* No display-only write may fire a trigger, clear an "unreachable" flag, or move `lastSuccessfulComm` needlessly (#402).
* The scope must be explicit; a wrong "unknown" on a state where null means something else is a new bug.

## Considered Options

* Keep today's behaviour (value and display stay)
* Overwrite the state with a placeholder value
* Keep the value, set its display text (`uiValue`) to "unknown", clear it when a real value arrives

## Decision Outcome

Chosen option: "keep the value, show 'unknown'". The mechanism is a write of the same value with
`uiValue="unknown"` (`_flag_null_unknown`), through `apply_states(clear_error=False, count_as_read=False)`:
one single-key write per flagged key, and a display-only write fires no trigger.

Measured on Indigo 2026.1 (first experiment, then jarvis 2026-12-02):

* A same-value write with `uiValue="unknown"` sets `states[key + ".ui"]` and the device list shows it on a
  sensor and on a relay. It works on `sensorValue` (Float), a relay's native `onOffState` (Bool), native
  and custom energy states and custom String states, and fires no "state changed" trigger.
* `.ui` lives on the server and survives a plugin restart. A write with the handler's own `uiValue`
  replaces "unknown". `uiValue=None` does not clear. Every write moves `lastSuccessfulComm`.
* A write with NO uiValue is inconsistent, so the plugin does not rely on it:

  | state | same value | different value |
  |---|---|---|
  | `sensorValue` | `.ui` removed | `.ui` removed |
  | `curEnergyLevel`, `accumEnergyTotal` (native on a relay, custom Number on a node) | KEPT | removed |
  | Bool `onOffState` | kept | kept |
  | String | kept | not measured |

  A plain write of the same value over an existing "<no meter>" text also keeps it.
* `uiValue=""` (single-key and batch) removed `.ui` in every case tested: Bool, String, native energy,
  custom Number.

So the only rule that holds everywhere measured is the explicit `""`.

### Scope: a declarative table on handlers

`ClusterHandler.null_state_keys` decides what is flagged. Its default filters `null_scope_keys`, which
reads the `unknown_on_null` table (attribute id to state keys) to the states the device has;
`_SensorHandler` overrides `null_scope_keys` through `flags_null_as_unknown`, and only for its measured
attribute (Min/MaxMeasuredValue are nullable and routinely null on a working sensor).

In scope: Temperature, Humidity, Illuminance, Pressure, Flow, CO2, PM2.5, TVOC (`sensorValue`);
DoorLock LockState (`onOffState`, `lockState`); ElectricalPower ActivePower (`curEnergyLevel`);
ElectricalEnergy CumulativeEnergyImported (`accumEnergyTotal`); Thermostat LocalTemperature
(`temperatureInput1`).

Out of scope, on purpose:

* OnOff, colour and switch: not nullable (a null there means the attribute was removed).
* LevelControl CurrentLevel, WindowCovering positions, Valve CurrentState and FanControl PercentSetting
  ARE nullable and are left out deliberately: they are positions and command targets, and need their own
  decision.
* Occupancy and contact (BooleanState): motion and contact drive automations directly, so they need their
  own decision, like SmokeCO and other life-safety states (the lock's Bool is flagged, so "no honest
  display" is not the reason).
* The AirQuality enum.
* PowerSource/battery: left for a separate decision.
* Thermostat setpoints, SystemMode and RunningState.
* ThreadNetworkDiagnostics, where a null has its own meaning (`accepts_null`); BasicInformation, which is
  identity strings (it does not use `accepts_null`); and every writable setting state, where ADR-0020 owns
  the "unknown" display.

Existing `accepts_null` / `accepts_null_attributes` opt-outs are unchanged and never flagged.

### Setting, repeating, clearing

* Every null flags; a repeat is free because `_write_changes_nothing` skips a key whose value and `.ui`
  already match, so a restart whose snapshot is still null does not write the null again (on its own that
  does not move the device's last-communication time).
* The snapshot prime collects the notices and settles them after its batch (in a `finally`), skipping a key
  the batch carried with a real value (a real value in the same snapshot wins, with no extra write).
* `_with_unknown_cleared` (in `apply_states`, every write) adds `uiValue=""` to any entry that has no
  `uiValue`, is not a writable setting, and whose held `.ui` is exactly "unknown". Only while flagged: an
  unconditional "" would make every write differ and defeat the #402 skip. The server-held `.ui` is the
  only source of truth, so this survives a restart.
* The INFO line is chosen after flagging and says only what happened: it names the states that now show
  "unknown", and says so plainly when the attribute maps to no state on the device, the marking failed, or
  a real reading arrived in the same report. A refused flag write warns once per state.

### Lock Toggle

`shown_on_state` treats an `onOffState` whose display text is "unknown" as unusable (as a non-bool already
is, #384), and so does one whose display text cannot be read; a missing text is trusted. A lock also
treats `lockState` shown as "unknown" as unusable (the two flag writes are separate and one may be
refused). Toggle then sends LockDoor, the safe direction, rather than unlocking from a stale "locked",
and warns once per device. The `onOffState` rule is in the shared helper because the same reasoning holds
for any device showing "unknown" on its on/off state; today only a lock can.

### Consequences

* Good, because the display stops vouching for a value the device no longer reports, while automations
  keep working from the stored value.
* Good, because a display-only write fires no trigger and never touches the error flag. A real reading
  that changes the value fires as usual.
* Bad, because the stored value and the display now disagree on purpose. The HTTP and WebSocket APIs
  return the raw state value; the `.ui` text is separate. The export bridge never reads `.ui`, so a
  re-exported accessory keeps publishing the stored value.
* Bad, because a lock's icon is expected to follow the stored value while the text says "unknown".

### Known limits (not measured)

`temperatureInput1` (no Matter thermostat on jarvis); `""` on `sensorValue`; a String written with a
changed value; whether Indigo's energy column shows the text. On a real Matter lock: the display text, the
icon, and whether `""` restores Indigo's own locked/unlocked text.

### Confirmation

`tests/test_null_attribute_update.py`, with `tests/indigo_fakes.py` modelling the measured table, and
`tests/test_plugin_module.py` for the node energy guard.

## More Information

Issue #397 item 2. Extends #374 (keep the last value), narrows nothing; ADR-0020 is untouched.

## For AI agents
- DO: add a state to a handler's `unknown_on_null` (or, for a sensor, set `flags_null_as_unknown`) only
  when null means "no reading" and the state is a measurement or lock state. `null_state_keys` decides.
- DON'T: list a writable setting state there (ADR-0020), or write `uiValue=""` unconditionally.
