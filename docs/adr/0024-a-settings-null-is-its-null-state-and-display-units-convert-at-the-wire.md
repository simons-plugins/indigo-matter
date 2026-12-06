---
parent: Decisions
nav_order: 24
title: "ADR-0024: A setting's null is written as its null_state, and display units convert only at the wire boundary"

status: "proposed"
date: 2026-12-06
decision-makers: solo (Simon)
consulted: none
informed: none
---
# ADR-0024: A setting's null is written as its null_state, and display units convert only at the wire boundary

## Context and Problem Statement

ADR-0002's registry could show a setting and write a number, but not write null. Several writable Matter
attributes are nullable, and for them null is the meaningful factory default ("restore the previous
value"): `StartUpOnOff`, and the lighting companions `StartUpCurrentLevel` and
`StartUpColorTemperatureMireds`. #360 recorded a null reading as an integer outside the bounds (255 for
`StartUpOnOff`, `DeviceSetting.null_state`) and showed it as a "Previous state" row, but could not offer it
as a choice: a user who had set a value could never put the device back.

Issue #441 adds the two lighting settings, and both are nullable. They also differ from every earlier
setting in a second way: they are better shown in other units than the device stores. A level is 1 to 254
on the wire and a percentage to the user. A colour temperature is mireds on the wire and kelvin to the user
(as the colour temperature control already is). Doing the conversion wherever it was convenient would let
the dialog, the state, the log text and the verification each disagree about which unit a number is in.

Two further facts shape the design:

* matter-server may not accept a JSON `null` as a `write_attribute` value. That is not verified (#360).
* The conversion can be lossy: 2700 K is 370 mireds, which is 2703 K. A verification that compared the
  read-back to the typed value in display units would call a write that landed a failure.

## Decision Drivers

* The null value must be one the whole plugin already understands, so seeds, validation, planning and the
  state machinery (ADR-0020) need no second code path.
* A write is verified by reading it back (ADR-0002), and a refused or ignored null write must read as the
  failure it is, not as an unreadable answer.
* One place for each translation, so the units cannot drift.
* Indigo binds a field's visibility to ONE other field's value, and offers no per-field change callback.

## Considered Options

* Null is a `null_state` integer everywhere inside the plugin; `apply_setting` is the one place it becomes a
  wire `None`. Display units convert only in `apply_setting` and when a handler turns a report into a state.
  The dialog is a Mode menu plus a typed value.
* A preset picker (a menu of the common values plus "previous").
* A checkbox ("use the previous value") beside the number field.
* Store wire units in the states and convert only for display.

## Decision Outcome

Chosen option: the first, because it extends the one mechanism #360 already built.

* `DeviceSetting.null_writable` makes `null_state` a legal PLANNED value. It is the one value outside the
  bounds that `coerce_value`, validation and planning accept, and only for a setting that declares it.
  `apply_setting` sends `None` for it and treats a `None` read-back as the same intent. A null intent with a
  `None` read-back is a success; with a number it is a failure that names what the device holds; with no
  answer it is unconfirmed, exactly as for a number. The read-back is still the only authority: no version
  check of matter-server is added, so a server that refuses a null write produces an honest failure.
* Optional `to_wire` / `from_wire` on `DeviceSetting` convert display units. Bounds, dialog values, seeds,
  planned values, states and log text are all in display units. Conversion happens only at the wire
  boundary: `apply_setting` writes `to_wire(value)` and judges the read-back in WIRE units, and a handler
  turns a report into a state with `from_wire`. The readings cache holds what the device said (wire units,
  `None` for null), because a re-prime replays it through the handler, so `DeviceSetting.reading_for_state`
  applies `to_wire` once more, to put a state value back into that cache.
* A write succeeded if and only if the wire read-back equals the wire value sent (`None` for a null intent).
  A near or clamped number is a failure even when it displays the same (128 for 127 is 50% either way, and
  a level read-back of 300 must not clamp to a landed 100%), and the failure says the wire values when the
  displays coincide. A number outside the attribute's `wire_range` is not a value at all, and a report
  outside it writes no state (a colour temperature of 0 mireds is not "0 K"). Such a report also makes the setting
  unread (`device_sync._drop_unrepresentable`): the state keeps its value and shows "unknown", and it is no longer
  "read this run" nor held in the readings cache, so the dialog seeds "not read" and a later choice is a real write.
* Bounds may come from a new strategy, `KelvinFromMiredLimits`, which reads the device's own
  `ColorTempPhysicalMinMireds` and `...MaxMireds` and converts them inward (ceil / floor) so every kelvin in
  range converts to a mired value inside the device's own range. Unlike `FromAttribute`, its limits are not
  evidence that the lamp implements the setting, so an unknown AttributeList withholds it (ADR-0003).
* A numeric `null_writable` setting is two dialog fields: `<key>Mode` (not read / previous / a set value) and
  the typed `<key>`, which is bound to the Mode menu. One helper folds (mode, text) into a single logical
  value, and everything downstream (editing, seeds, validation, planning) sees only that. "A set value"
  with blank text, or with the null encoding typed, is a validation error on the text field.

### Consequences

* Good, because every existing mechanism (seeds, ADR-0020's unread handling, `settingsError`) works for null
  without a second path, and a setting that is not `null_writable` behaves as before.
* Good, because a lossy conversion cannot make a landed write look like a failure.
* Bad, because the null encoding (255, 65535) is a plugin value that can appear in a state, and a trigger
  built on it sees a number; `uiValue` shows the words. The encoding must stay outside every setting's bounds.
* Bad, because the Mode menu adds a field and a binding per setting to the hand-kept `Devices.xml`, held by
  the parity test.
* Bad, because the readings cache now differs from the state value, and anything that writes it must use
  `DeviceSetting.reading_for_state`.
* Bad, because wire level 0 ("minimum level") reads as 1%: the percentage setting has no 0%, so a lamp
  that holds the minimum shows 1%, and a landed write of 1% is judged on the wire (3), not on that display.
* Bad, because a kelvin value can read back a few kelvin different from the one typed (the device stores
  mireds). The state keeps the typed value after a landed write; a later report shows the converted one.

### Confirmation

`tests/test_startup_settings_441.py` holds the null-intent and unit-conversion promises (every percent
round-trips, kelvin bounds map inside the mired range, every (intended, read-back) combination, seeds in
every state, untouched Save plans nothing). `tests/test_plugin_module.py`'s parity tests enforce the Mode
fields and their bindings. Not yet confirmed on hardware: that matter-server and a real lamp accept a write
of null. This ADR stays proposed until that has been observed.

## Pros and Cons of the Options

### A `null_state` integer, with one wire boundary

* Good, because it reuses #360's encoding and the seeds machinery.
* Bad, because a reader must know a state of 255 can mean null.

### A preset picker

* Good, because the dialog is one field.
* Bad, because a brightness or temperature has no short list of right answers, and the colour temperature
  range differs per lamp.

### A checkbox beside the number field

* Good, because it reads naturally.
* Bad, because it is the same two fields as the Mode menu with a second way to be inconsistent (box ticked,
  number typed), and it leaves "not read yet" nowhere to go.

### Wire units in the states

* Good, because no conversion happens on a report.
* Bad, because a trigger or control page would show 254 or 370, and the colour temperature control is
  already in kelvin.

## More Information

Extends [ADR-0002](0002-writable-settings-are-a-declarative-registry.md) and builds on
[ADR-0003](0003-attributelist-is-the-capability-authority.md) and
[ADR-0020](0020-a-settings-state-is-trusted-in-the-dialog-only-once-read-this-run.md). Issues: #441, #360.
ADRs are immutable once accepted, so ADR-0002 is not edited; this one supersedes nothing.

## For AI agents
- DO: encode a setting's null as its `null_state` everywhere inside the plugin, and let `apply_setting` be
  the one place that sends `None`.
- DO: keep bounds, seeds, planned values, states and log text in display units; convert only in
  `apply_setting` and in the handler's report-to-state step.
- DO: keep a `null_state` outside the setting's bounds.
- DON'T: add a matter-server version check for null writes; the read-back already makes a refusal a failure.
- DON'T: cache a display value where a device reading belongs (`reading_for_state`).
