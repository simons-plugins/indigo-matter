---
parent: Decisions
nav_order: 21
title: "ADR-0021: An attach reconcile succeeds and reports the devices that failed"

status: "proposed"
date: 2026-12-01
decision-makers: solo (Simon)
consulted: none
informed: none
---
# ADR-0021: An attach reconcile succeeds and reports the devices that failed

## Context and Problem Statement

`EndpointRegistry.reconcileNow` (bridge node) ran every create and update in plain loops. The first
device that threw stopped every later device and the `attach` answered with an error. The plugin
treats a failed attach as "not attached": it drops every `set_state`, and retries about every 30
seconds, so one permanently bad device left the healthy ones visible in the ecosystems but going
stale. A first attempt (issue #379, local branch `wip/379-per-device-isolation`) tried every device but
still threw one error at the end, which changed nothing about that outcome.

## Decision Drivers

* A failure of one device must not cost the others.
* The plugin must stay attached, and must be told which devices failed.
* A protocol version bump halts export (version skew fails closed, BRIDGE_PROTOCOL invariant 5)
  for every install until its node is updated by hand.
* Existing plugins must keep working against a new node.

## Considered Options

* Throw one aggregated error at the end (the rejected first attempt)
* Bump `protocolVersion` to 3 and change the attach answer
* Succeed, and report the failures in a new additive `StatusReport.failedEndpoints` field

## Decision Outcome

Chosen option: "Succeed, and report the failures in a new additive field".

* An attach reconcile attempts EVERY device, resolves, and returns a StatusReport whose
  `failedEndpoints` lists each failure: device, label, role, `publishedAs`, a `stage` from a closed set
  (`create`, `state`, `update`, `recreate`, `rekey`, `remove`), whether the node still holds an endpoint
  for it (`live`), the error `code` it would have produced, and a prose `reason`. The list is current
  (each reconcile replaces it, `upsert_endpoint` sets or clears its device's entry,
  `remove_endpoint` clears it) and memory only. Every StatusReport carries it, empty when none failed.
* `protocolVersion` stays 2. The field is additive, the precedent `driftChecked`, `warnings`,
  `subscriptionChurn` and `sessionHygiene` set: unknown fields are ignored within a version. A bump
  would make every install refuse to attach until the node was updated by hand.
* Checks that can be made BEFORE any mutation stay whole-attach failures: the version check, the
  envelope/duplicate/unknown-role checks, `assertSupported`, the mass-removal guard, refuse-to-start,
  a node that is not started, and a rekey whose source is not live.
* Removals and rekeys are isolated like creates and updates: a failed close keeps its endpoint and the
  batch goes on (a recreate whose removal failed skips its create); a failed rekey restores the old
  identity.
* For plugins that do not read the field, each failed device raises one `warnings` entry keyed
  `export-failed:<id>`, text starting `export failed for device`, withdrawn on recovery.
* `ConfigurationVersion` is bumped once if any add or close succeeded, whatever else failed.

### Consequences

* Good, because the plugin stays attached and the other devices keep receiving state.
* Good, because the failure is named and structured, and old plugins still see a warning.
* Bad, because an old plugin sees every attach as a success: a `remove`-stage failure under
  `replace_all` and a `rekey`-stage failure are invisible to it and defeat a rollback it does on a
  refused attach (BRIDGE_PROTOCOL §4.3).
* Bad, because "attach succeeded" now means "the reconcile ran"; a client must read the list.
* Bad, because the node change reaches nobody until bridge-node 0.19.0 is published and the plugin
  pin moves, and the plugin does not act on the field until a follow-up change.

### Confirmation

`bridge-node/test/registry.test.ts` ("an attach reconcile attempts every device ..."),
`bridge-node/test/protocol.test.ts`, `bridge-node/test/fixtures.test.ts`, `bridge-node/test/restore.test.ts`,
`tests/test_bridge_protocol_frames.py`, and the golden frames `attach_with_failed_endpoint` and
`get_status_failed_endpoints`.

## More Information

Issue #379. BRIDGE_PROTOCOL.md §3.1 and §4.3.

## For AI agents
- DO: read `failedEndpoints` after any successful attach or status read, and treat an absent key as
  "unknown" (an older node), never as "none failed".
- DON'T: bump `protocolVersion` for an additive field, or turn a per-device failure back into a
  whole-attach error.
