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
* No write may fire a trigger, clear an "unreachable" flag, or move `lastSuccessfulComm` needlessly (#402).
* The scope must be explicit; a wrong "unknown" on a state where null means something else is a new bug.

## Considered Options

* Keep today's behaviour (value and display stay)
* Overwrite the state with a placeholder value
* Keep the value, set its display text (`uiValue`) to "unknown", clear it when a real value arrives

## Decision Outcome

Chosen option: "keep the value, show 'unknown'". The mechanism is a write of the same value with
`uiValue="unknown"` (`_flag_null_unknown`), through `apply_states(clear_error=False, count_as_read=False)`.

Measured on Indigo 2026.1 (not re-derived here):

* A same-value write with `uiValue="unknown"` sets `states[key + ".ui"]` and the device list shows it. It
  works on the native `sensorValue` (Float), a relay's native `onOffState` (Bool) and custom String
  states, and fires no "state changed" trigger (triggerEvents default or False).
* A later write with no `uiValue` removes `.ui` on a Float, but on a Bool or String the "unknown" text
  stays, even when the value changes. So the plugin clears it explicitly.
* `uiValue=""` (single-key and batch) removes `.ui` on Bool and String. `uiValue=None` does not clear.
* A later write with the handler's own `uiValue` replaces "unknown".
* `.ui` lives on the server and survives a plugin restart. Every write, display-only included, moves
  `lastSuccessfulComm`.

### Scope: a declarative table on handlers

`ClusterHandler.unknown_on_null` maps attribute id to the state keys that show "unknown";
`null_state_keys` filters it to keys the device has. The table is both scope and map.

In scope: Temperature, Humidity, Illuminance, Pressure, Flow, CO2, PM2.5, TVOC (`sensorValue`);
DoorLock LockState (`onOffState`, `lockState`); ElectricalPower ActivePower (`curEnergyLevel`);
ElectricalEnergy CumulativeEnergyImported (`accumEnergyTotal`); Thermostat LocalTemperature
(`temperatureInput1`).

Out of scope, on purpose:

* Occupancy, BooleanState (contact), the AirQuality enum: the state is a bool or an enum with no
  honest "no reading" display here, and an unreported sensor is not "unknown" in the way a number is.
* OnOff, LevelControl, WindowCovering, Valve, fan, colour, switch: a null there means the attribute was
  removed (not nullable), and their displays are the device's position, left alone deliberately.
* PowerSource/battery: left alone deliberately; a battery that stops reporting is better served by its
  own handling.
* SmokeCO and other life-safety states: showing "unknown" next to a smoke alarm needs its own decision.
* Basic information, thread diagnostics (null has meaning there, `accepts_null`), and every writable
  setting state: ADR-0020 owns their "unknown".

Existing `accepts_null` / `accepts_null_attributes` opt-outs are unchanged and never flagged.

### Setting, repeating, clearing

* Every null flags; a repeat is free because `_write_changes_nothing` skips a key whose value and `.ui`
  already match, so a restart whose snapshot is still null writes nothing.
* The snapshot prime collects flags and writes them after its batch, skipping a key the batch wrote with a
  real value (a real value in the same snapshot wins).
* `_with_unknown_cleared` (in `apply_states`) adds `uiValue=""` to an entry that has no `uiValue` when the
  held `.ui` is "unknown" and the state is not numeric and not a setting. Only while flagged: an
  unconditional "" would make every write differ and defeat the #402 skip. Numeric states clear
  themselves (measured); `""` on a numeric state was not measured, so it is not sent.
* The server-held `.ui` is the only source of truth. No in-memory set, so it survives a restart.
* The INFO line names the flagged states; unflagged attributes keep the old wording.

### Lock Toggle

`shown_on_state` treats an `onOffState` whose display text is "unknown" as unusable (as a non-bool already
is, #384), so a Toggle on a lock sends LockDoor (the safe direction) rather than unlocking from a stale
"locked". The rule is in the shared helper because the same reasoning holds for any device showing
"unknown" on its on/off state; today only a lock can.

### Consequences

* Good, because the list stops vouching for a value the device no longer reports, while automations keep
  working from the stored value.
* Good, because no trigger fires and the error flag is never touched.
* Bad, because a lock's icon still follows the stored value while the text says "unknown".
* Bad, because the stored value and the display now disagree on purpose; a user reading the state through
  the API sees the value without the text.

### Known limits (not measured)

Never measured on a real Matter lock, a sensor's `onOffState`, a thermostat's `temperatureInput1`, or `""`
on a numeric state.

### Confirmation

`tests/test_null_attribute_update.py`, with `tests/indigo_fakes.py` modelling the measured `.ui` rules.

## More Information

Issue #397 item 2. Extends #374 (keep the last value), narrows nothing; ADR-0020 is untouched.

## For AI agents
- DO: add a state to a handler's `unknown_on_null` only when null means "no reading" and the state is
  a measurement or lock state.
- DON'T: list a writable setting state there (ADR-0020), or write `uiValue=""` unconditionally.
