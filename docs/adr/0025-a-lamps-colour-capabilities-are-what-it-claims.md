---
parent: Decisions
nav_order: 25
title: "ADR-0025: A lamp's colour capabilities are what it claims; unknown never strips an existing device"

status: "proposed"
date: 2026-12-06
decision-makers: solo (Simon)
consulted: none
informed: none
---
# ADR-0025: A lamp's colour capabilities are what it claims; unknown never strips an existing device

## Context and Problem Statement

`ColorControlHandler` created every endpoint with a ColorControl cluster as a full-colour device
(`SupportsColor`, `SupportsRGB`, `SupportsWhite`, `SupportsWhiteTemperature` all true). White-spectrum bulbs
(device type 268, ColorTemperature feature only) therefore showed a colour picker in clients (issue #445).
ADR-0003 already makes the AttributeList the only capability evidence, but it covers settings and states, not
these props, and says nothing about a device that already exists.

## Decision Drivers

* A lamp must not be offered a control it cannot honour, and a command for one must not be sent as if it worked.
* A partial interview is normal: a device can be created before its AttributeList is cached.
* Rewriting props restarts the device and rebuilds its states, so a rewrite must happen only on a real change.
* A transient missing list must not strip a working colour lamp.

## Considered Options

* Keep the all-true default (today)
* Default to full colour until a list proves otherwise
* Claim nothing until the lamp reports it, and correct existing devices from the same evidence

## Decision Outcome

Chosen option: "Claim nothing until the lamp reports it".

From the ColorControl AttributeList on the lamp's endpoint:

| AttributeList contains | Props |
|---|---|
| 0, 1, 3 or 4 (hue, saturation, X, Y) | `SupportsColor`, `SupportsRGB` |
| 7 (ColorTemperatureMireds) | `SupportsColor`, `SupportsWhite`, `SupportsWhiteTemperature` |
| neither | all four false (a plain dimmer) |

Indigo's props nest (RGB and White need Color; WhiteTemperature needs White), so a CT-only lamp is Color +
White + WhiteTemperature with RGB off. FeatureMap and ColorCapabilities are not consulted: attribute 7 is
mandatory with the ColorTemperature feature, so the list says the same thing and is already the authority.

* **New device, no list:** a plain dimmer, no colour props.
* **Existing device:** the same table is applied in `_reassert_capability_props`, in both directions (upgrade
  when the lamp later claims a capability, downgrade a device an older version created full-colour), and only
  when something differs.
* **Existing device, list unknown** (absent, empty or partly unparseable): props are left exactly as they are.
* A colour or white-temperature action for a capability the device does not carry is refused with a log line.

### Consequences

* Good, because clients show only the controls a lamp has.
* Bad, because a lamp whose list is never reported stays a plain dimmer, by design.
* Bad, because the props write restarts the device once when it changes.

### Confirmation

`tests/test_colour_capabilities_445.py`: creation per evidence, late upgrade, downgrade, unknown leaving props
untouched (the replace is made to fail if called), and the refused actions.
