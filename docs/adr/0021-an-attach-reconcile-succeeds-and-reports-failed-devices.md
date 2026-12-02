---
parent: Decisions
nav_order: 21
title: "ADR-0021: An attach reconcile succeeds and reports the devices that failed"

status: "accepted"
date: 2026-12-02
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

Chosen option: "Succeed, and report the failures in a new additive field", because it is the only
option that keeps the plugin attached and the healthy devices fresh, tells the plugin exactly what
failed, and needs no protocol version bump that would halt export on every install.

* An attach reconcile attempts EVERY operation, resolves, and returns a StatusReport whose
  `failedEndpoints` lists each failure. **The list is per accessory identity**: one entry per failed
  operation, keyed on `publishedAs`, with `publishedAs`, `label` and `role` describing the identity
  the operation was about and `indigoDeviceId` the device it was asked for under. A device may have
  several entries (a migrate onto an exported device whose old identity will not close fails once per
  identity); for one identity the latest wins. `stage` is a closed set (`create`, `state`, `update`,
  `recreate`, `rekey`, `remove`), `live` means "the node still publishes THIS identity" (whether a
  device has an endpoint is read from `endpoints`), `code` is the error it would have produced, and
  `reason` is prose. The list is current (a reconcile that reaches mutation replaces it, a refused
  attach leaves the previous one; `upsert_endpoint` sets or clears the identity it touched;
  `remove_endpoint` clears the removed device's entries) and memory only. Every StatusReport carries it.
* `protocolVersion` stays 2. The field is additive, the precedent `driftChecked`, `warnings`,
  `subscriptionChurn` and `sessionHygiene` set: unknown fields are ignored within a version. A bump
  would make every install refuse to attach until the node was updated by hand.
* Checks that can be made BEFORE any mutation stay whole-attach failures: the version check, the
  envelope/duplicate/unknown-role checks, `assertSupported`, the mass-removal guard, refuse-to-start,
  a node that is not started, and a rekey whose source is not live or is claimed twice.
* Removals and rekeys are isolated like creates and updates: a failed close keeps its endpoint and the
  batch goes on (a recreate whose removal failed, and a create blocked by an endpoint that would not
  close, are skipped rather than adding a second endpoint). Rekeys follow ADR-0011 ("a rekey closes nothing") as far as it can be kept:
  a rekey whose target device is still held by an endpoint that is not leaving it is BLOCKED before
  anything is mutated (computed for the whole batch to a fixed point, so the result does not depend on the
  order of the desired list) and reported, the identity staying with its old device. A re-wiring failure
  puts the identity back under the device it drove before; if a rekey that landed earlier in the same pass
  holds that key, that rekey is rolled back to its own source first (recursively), so a healthy accessory
  is never sacrificed for another's failure. A failure of a rekey's trailing update leaves the rekey
  applied.
* **Withdrawal is the last resort, and it has a cost.** The whole rollback chain is checked for
  feasibility before any endpoint is re-wired, so a chain that cannot be undone disturbs nothing. A
  re-wiring that fails part-way cannot be predicted: rollbacks already done stay done (and are reported),
  so withdrawal needs two independent wiring failures in one pass, and an accessory may be rolled back
  although another is then withdrawn anyway. Only then is the accessory withdrawn from the tree through the same teardown an
  un-export uses; its identity stays in the map as orphaned, so the next attach recreates it under the
  same number. This contradicts ADR-0011's promise for that accessory: it loses its room and its
  automations in every ecosystem even though its number returns. It is still chosen over leaving the
  endpoint in the tree: an endpoint that no device id tracks is published to every ecosystem but can
  never receive a command or a state, so it would look alive and be dead. If the withdrawal's close also
  fails, the entry says the accessory is still published and untracked.
* **An accessory whose command watcher cannot be wired is never silent.** If a re-wire (including the
  restore of a failed one) fails, the endpoint stays tracked but is flagged unwired: it gets a `rekey`
  entry (`live: true`, saying its commands do not reach Indigo), every later attach and upsert re-wires it
  first, and the entry is cleared only when that works.
* **A broken bridge must not read as N broken devices.** After the first failure and at the end the
  registry checks the aggregator endpoint's lifecycle (matter.js 0.18 `isGone`/`isReady`) and fails the
  whole attach with `internal` naming the cause when it is unhealthy; and a reconcile that attempted at
  least two operations, where every one failed AND nothing is published afterwards, fails the whole attach
  (`all N operations failed; first: ...`): refusing then costs no healthy device anything. With any endpoint
  still live the attach resolves with its entries, since refusing it would leave the plugin unattached and
  those devices stale, which is the problem this decision exists to fix. One device failing alone still
  succeeds with one entry.
* For plugins that do not read the field, each failed operation raises one `warnings` entry keyed
  `export-failed:<publishedAs>`, text starting `export failed for device`, withdrawn on recovery.
* `ConfigurationVersion` is bumped once if any add or close succeeded, whatever else failed.

**Plugin-side handling (plugin 2026.40.0, issue #379 part 2).** The plugin reads the list after every
attach and status poll and acts on it, only when the key was SENT (an absent key is "unknown"):

* **Warn once per identity.** One WARNING per failed `publishedAs`, naming the Indigo device (name and
  id), what failed at that `stage`, whether the accessory is still in the ecosystems (`live`) and the node's
  `reason`. Latched on `(stage, live)`: a standing failure is said once, a change is said again. The latch
  survives a reconnect (a bouncing socket must not repeat it) and starts empty each plugin run. An entry
  that could not be parsed is counted and said once. When an identity leaves the list, "exported again" is
  logged only if the device now has an endpoint in `endpoints`; otherwise it was un-exported and the latch
  is dropped silently. The node's own prefixed `warnings` are not repeated when the list was sent.
* **Retry rule.** A device with a failure entry and no endpoint cannot take `set_state`, so a state change
  for it sends a full `upsert_endpoint` instead, at most once per device per 60 seconds and one in flight,
  and reads `get_status` back (the upsert answers only an endpoint number). A device whose failure is
  `live: true` and has an endpoint keeps receiving `set_state`.
* **Debt rule.** The outstanding un-export debt (`replace_all`) is not discharged while the status lists a
  `remove`-stage entry, because that accessory is still published; the plugin warns with the count, keeps
  the debt (so the next attach carries `replace_all` again) and, in the attach-handler path, keeps the client
  and agent running.
* **Callers that report success.** A migrate checks that its new identity and device have no entry before
  confirming; the failure is logged and the dialog says it was saved but not applied.
* **Two health states, final under ADR-0007.** `matterBridgeHealth` gains `exportFailures` (Integer count,
  `-1` with uiValue "unknown" when the node did not send the list or health is unknown, never 0) and
  `exportFailuresDetail` (failed device names, bounded, empty when none). The export dialog marks a
  failed row from the same in-memory snapshot.
* **Refused-attach texts** say a node is older than 0.19.0 only when its hello version proves it.

### Consequences

* Good, because the plugin stays attached and the other devices keep receiving state.
* Good, because the failure is named, structured and attributed to the right identity, and old plugins
  still see a warning.
* Bad, because an old plugin (plugin 2026.39.11 until the plugin-side handling ships) sees every attach
  as a success: under `replace_all` a `remove`-stage failure leaves the endpoint published while the
  plugin clears its un-export debt (and stops the node, so the memory-only warning is never read), and a
  `rekey`-stage failure leaves the identity driven by the old device while the plugin confirms the
  migrate.
* Bad, because "attach succeeded" now means "the reconcile ran"; a client must read the list.
* Bad, because a refused attach leaves the previous list in place, so a client must read it alongside the
  attach outcome, not instead of it.
* Bad, because a reconcile in which every operation fails and nothing ends up published (for example two
  unrelated create failures on an empty bridge) is a whole-attach error even if the causes are unrelated.
* Bad, because the node change reaches nobody until bridge-node 0.19.0 is published and the plugin pin
  moves; plugin 2026.40.0 reads the field but sees it only from a 0.19.0 node.

### Confirmation

`bridge-node/test/registry.test.ts` ("an attach reconcile attempts every device ..." and "failures are
per accessory identity ..."), `bridge-node/test/protocol.test.ts`, `bridge-node/test/fixtures.test.ts`,
`bridge-node/test/restore.test.ts`, `bridge-node/test/persistence.test.ts`,
`tests/test_bridge_protocol_frames.py`, `tests/test_export_failures_379.py` (the plugin-side handling),
and the golden frames `attach_with_failed_endpoint` and
`get_status_failed_endpoints`.

## More Information

Issue #379. BRIDGE_PROTOCOL.md §3.1 and §4.3. Builds on repo ADR-0011 (a driving-device
change is a reconcile rekey) and ADR-0014 (advisory bounds failures are logged, not fatal, which is why a
bounds failure is still not a `failedEndpoints` entry).

## For AI agents
- DO: read `failedEndpoints` after any successful attach or status read, and treat an absent key as
  "unknown" (an older node), never as "none failed".
- DO: read whether a DEVICE has an endpoint from `endpoints`; `live` is about the identity.
- DON'T: bump `protocolVersion` for an additive field, or turn a per-device failure back into a
  whole-attach error.
