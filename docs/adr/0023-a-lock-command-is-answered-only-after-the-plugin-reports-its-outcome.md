---
parent: Decisions
nav_order: 23
title: "ADR-0023: A lock command is answered only after the plugin reports its outcome"

status: "accepted"
date: 2026-12-05
decision-makers: solo (Simon)
consulted: none
informed: none
---
# ADR-0023: A lock command is answered only after the plugin reports its outcome

## Context and Problem Statement

A controller's command reaches the plugin as a one-way `command` event (BRIDGE_PROTOCOL §5). The bridge
node answers the controller as soon as the frame is written to the socket. What the plugin then does is
invisible to the node: if `handler.dispatch` raises, the role does not define the command, the device is
gone from Indigo, or the single command worker is wedged behind another call (`COMMAND_TIMEOUT`, 30 s),
the plugin only logs. Its timeout line says so itself: "the ecosystem that sent it already shows it as
done".

For a lamp that is tolerable: `_correct` pushes the real state back. For a lock it is not (issue #426).
Apple Home is told Lock or Unlock succeeded when nothing was sent to the lock. `lockState` does not move,
so a controller that re-reads sees the old value, but the command was acknowledged.

PR #425 (#423) closed the case where no plugin is attached: the node fails the invoke. This ADR covers
the case where a plugin is attached and then fails to act.

## Decision Drivers

* A person at a door must not be told a lock command succeeded when it was never handed to Indigo.
* A command reported as failed should not then run. Unlocking a door some seconds after the controller
  said "failed" is worse than today's fault.
* The plugin and the bridge node are released separately, and a pin bump does not reach existing installs
  on its own. Every pairing of old and new must keep working at least as well as today.
* The happy path must not get noticeably slower.
* The envelope grammar (§1) has requests in one direction only, plugin to node, handled strictly in
  receipt order. Keep both.

## Considered Options

1. Leave it: log only (today).
2. The node waits for the lock's `lockState` to change before answering.
3. The plugin reports each lock command's outcome; the node holds the invoke open for a bounded time.
4. The same as 3, for every role.

## Decision Outcome

Chosen option: 3, for the `doorLock` role only.

### The frames (additive; `protocolVersion` stays 2)

* `attach` gains an optional argument `"commandResults": true`. A plugin that sends it promises to answer
  every `command` event that carries a `commandId`. The plugin sends it on every attach, including a
  re-attach on a live socket.
* For a `doorLock` `lock` or `unlock`, and only when the socket the event is written to attached with
  `commandResults: true`, the `command` event's `data` gains `"commandId": "<opaque string>"`, unique for
  the life of the node process.
* New request, plugin to node: `command_result` with
  `{"commandId": "<str>", "ok": <bool>, "reason": "<str, optional>"}`. The node answers
  `{"accepted": <bool>}`: `true` when it was still waiting for that id on that socket, `false` when it
  was not (already timed out, already answered, unknown, or sent out on another socket). `false` is not
  an error response. A malformed request gets `malformed_args` as usual.

The flag belongs to the socket, not to the node. It is stored with that socket's client state before the
attach reconcile starts, and "send a `commandId` and wait" is decided from the same socket the event is
written to, in the same step.

No version bump. Invariant 5 prefers a bump over a permanent capability gate where an old peer silently
ignoring a new field could do something wrong (the `publishedAs` ruling). Here silence in either mixed
pairing produces today's behaviour and never a wrong action, so a gate is acceptable:

| plugin | node | behaviour |
|---|---|---|
| old | new | no `commandResults`, so the node sends no `commandId` and does not wait: today's behaviour |
| new | old | no `commandId` arrives, so the plugin sends no result: today's behaviour |
| new | new | the behaviour below |

The node must never wait on a client that did not ask for it. An old plugin drops the unknown
`commandId` silently and would never answer, and every lock command would then fail after the full wait.
An old plugin attaching after a new one gets today's behaviour, because the flag is per socket.

### Node behaviour

**The lock's behaviour must not hold matter.js's state lock during the invoke.** By default matter.js
locks a behaviour's state for the whole of a command invoke (`ClusterBehavior.lockOnInvoke`, applied in
`ProtocolService.invokeCommand`), and releases it only when the handler's promise settles. The plugin's
`set_state` for the same lock needs that lock, and frames from one socket are handled in order. So a
`set_state` that arrived before the `command_result` would wait on the invoke while the invoke waited on a
result queued behind it: a successful lock would be reported as failed after the full wait, and every
other frame on the socket would stall with it. `IndigoDoorLockServer` therefore sets
`lockOnInvoke = false`, as matter.js's own commissioning servers do. Its overrides write no state, so the
invoke needs no lock.

`lockDoor`/`unlockDoor` return a promise. The node writes the event, starts the wait when the frame is
written, and waits for the matching `command_result`:

* `ok: true`: the invoke succeeds. `lockState` is still moved only by the plugin's `set_state`.
* `ok: false`: the invoke fails with Matter `Failure`, the status the other undeliverable lock paths
  already use (#423), and one log line carries `reason`.
* No result within **8 seconds**: the invoke fails with `Failure`, and one log line says the plugin did
  not answer.
* The wait fails at once, same status, when: the socket it went out on stops being the attached client
  (it closed, or another client attached and superseded it), the endpoint is removed or recreated, or the
  node is shutting down.
* A result that arrives after the wait ended gets `accepted: false`. If it says `ok: true` the node logs
  that the controller was told "failed" for a command the plugin reports it then carried out.
* Two commands for the same lock may be in flight at once, each with its own id. The plugin's single
  worker runs them in arrival order.

Not delivered at all (no client attached) stays as #423 made it: fail immediately, no wait.

### Plugin behaviour

`ok: true` is sent only when `handler.dispatch` returned normally and reported neither "role does not
define this" nor a no-op reason. Everything else is `ok: false` with a short reason.

**Every `command` that carries a `commandId` is answered**, whichever path it leaves by: not exported, a
role that cannot bridge it, the bridge stopping, the device gone from Indigo, the device lookup raising,
the dispatch raising, a command the role does not define, a no-op, or expired. An exception before
`handler.dispatch` returns is `ok: false`; an exception after it returned normally does not change
`ok: true`. The answer is sent from the completion of the worker's future (or at once on the event loop
for a refusal decided there), not after the 30-second `COMMAND_TIMEOUT` wait, so a call that returns late
is still answered. The one case that cannot be answered is a `command` frame the plugin cannot parse; the
node's wait ends it.

**A lock command that waited too long is not run.** The plugin records when the event arrived
(monotonic). Immediately before `handler.dispatch`, after the device lookup, if more than **5 seconds**
have passed it does not dispatch; it logs, and reports `ok: false, reason: "expired"`. The 3 seconds
between the plugin's 5 and the node's 8 are for the Indigo call itself. This is what stops a command
queued behind a wedged device from unlocking a door long after the controller gave up. It also means a
lock command stuck behind a long run of other commands in the single worker is refused rather than run
late.

### What the answer does and does not mean

`ok: true` means the Indigo call returned without raising: `indigo.device.lock`/`unlock` for a lock, or
`turnOn`/`turnOff` for a device exported as a lock but driven as the relay it is. It says nothing about
the owning plugin, the radio or the bolt. The lock's real state still reaches the controller only through
`set_state`. This ADR removes "told done, never sent"; it does not add "confirmed locked".

### The two times, and the controller's own patience

The 8 and 5 seconds are measured on the node and the plugin. The driver "reported as failed, then not
run" also depends on a third clock nobody here controls: how long the controller itself waits for the
answer. matter.js imposes no limit on a handler's promise, but a controller may give up sooner than 8
seconds. If it gives up before the plugin's 5-second expiry, it can show a failure for a command that
still runs, and the node cannot see that happen.

So the measurement is a gate, not a footnote: before the node release that carries this, the wait is
tried on the test rig from Apple Home with a deliberately delayed answer. If a controller gives up sooner
than 8 seconds, both numbers are lowered together, keeping the plugin's expiry at least 3 seconds below
the node's wait and the node's wait below the controller's. Changing the two numbers on that evidence
does not need a new ADR; changing the rule does.

### Consequences

* Good, because a lock command the plugin could not hand to Indigo is now reported to the controller as
  failed, and one that expired in the queue is not run late.
* Good, because old and new plugins and nodes mix safely, with no forced upgrade.
* Bad, because the invoke is held open while the plugin works. Normally that is the time of one Indigo
  call; at worst 8 seconds.
* Bad, because one window remains: a dispatch that starts inside 5 seconds and whose Indigo call then
  blocks for more than about 3 seconds is reported as failed and may still complete. The late-result log
  line names it.
* Bad, because a controller less patient than the plugin's expiry reopens the fault, unseen by the node
  (see above).
* Bad, because other roles keep today's optimistic answer. That is deliberate (see option 4).

### Why not the others

* **1, leave it.** The fault is on a lock.
* **2, wait for `lockState` to change.** A lock that is already in the requested state never changes. A
  real bolt can take longer than any wait a controller will tolerate. And it would tie the answer to
  the device's reporting rather than to whether the command was sent.
* **4, every role.** A slider drag sends many `setLevel` commands a second; holding each invoke open
  behind a single FIFO worker would make lights feel slow, to fix a fault `_correct` already repairs.
  A role can be added later by sending it a `commandId`; the frames allow it.

### Known limits (not measured)

* How long Apple Home, Alexa and Google wait for a lock invoke response, and what each shows on a
  delayed `Failure`. Apple Home is the release gate above; the other two are not on the test rig.
* Whether Indigo raises, rather than only logging, for a disabled device or one whose interface is
  offline. If it only logs, such a command is answered `ok: true`.
* Whether closing the matter.js node waits on an invoke that is still pending; the node fails every
  pending wait first, so it should not matter.

### Confirmation

Shared golden frames for the new `attach` argument, the `command` event with `commandId`, and
`command_result` with both answers, checked by both suites. BRIDGE_PROTOCOL §3 (new `command_result`),
§3.1 and §5 are updated in the same change, including §5's sentence that no such frame exists.

Node tests: success; explicit failure; timeout; socket closed while waiting; a new client attaching while
a wait is pending; an old client attaching after a new one (no `commandId`, no wait); endpoint removed
during the wait; two lock commands for one endpoint in flight; a late result; and a `set_state` for the
lock sent BEFORE its `command_result`, which must apply at once and not delay the result.

Plugin tests: one per exit path listed above; the device lookup raising; a dispatch that returns after
`COMMAND_TIMEOUT` still answers; the 5-second expiry with a dispatcher that raises if called, checked
after the device lookup; no result sent when no `commandId` came.

Then, on the test rig from Apple Home: a lock and an unlock, one forced failure, and the delayed-answer
measurement.

## More Information

Issue #426. Builds on #423/#425 (no client attached) and BRIDGE_PROTOCOL §5. Needs a bridge node
release, then a pin bump; existing installs get the node through the plugin's update menu item.

## For AI agents
- DO: send `commandId` only on a socket that attached with `commandResults: true`, and only for the
  roles this ADR names.
- DO: keep `lockOnInvoke = false` on the door-lock behaviour for as long as its invoke can wait.
- DO: answer every `command` that carries a `commandId`, including the ones not run.
- DON'T: run a lock command after its expiry, and DON'T move `lockState` from a `command_result`; only
  `set_state` does that.
- DON'T: make the node wait for other roles without a new decision.
