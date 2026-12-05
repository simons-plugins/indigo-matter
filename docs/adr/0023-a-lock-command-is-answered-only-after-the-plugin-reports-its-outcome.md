---
parent: Decisions
nav_order: 23
title: "ADR-0023: A lock command is answered only after the plugin reports its outcome"

status: "proposed"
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
* The envelope grammar (§1) has requests in one direction only, plugin to node. Keep it.

## Considered Options

1. Leave it: log only (today).
2. The node waits for the lock's `lockState` to change before answering.
3. The plugin reports each lock command's outcome; the node holds the invoke open for a bounded time.
4. The same as 3, for every role.

## Decision Outcome

Chosen option: 3, for the `doorLock` role only.

### The frames (additive; `protocolVersion` stays 2)

* `attach` gains an optional argument `"commandResults": true`. A plugin that sends it promises to answer
  every `command` event that carries a `commandId`.
* For a `doorLock` `lock` or `unlock`, and only when the attached client sent `commandResults: true`, the
  `command` event's `data` gains `"commandId": "<opaque string>"`, unique for the life of the node
  process.
* New request, plugin to node: `command_result` with
  `{"commandId": "<str>", "ok": <bool>, "reason": "<str, optional>"}`. The node answers
  `{"accepted": <bool>}`: `true` when it was still waiting for that id, `false` when it was not (already
  timed out, already answered, or unknown). `false` is not an error response.

No version bump, because neither mixed pairing can do harm (the test of invariant 5):

| plugin | node | behaviour |
|---|---|---|
| old | new | no `commandResults`, so the node sends no `commandId` and does not wait: today's behaviour |
| new | old | no `commandId` arrives, so the plugin sends no result: today's behaviour |
| new | new | the behaviour below |

The node must never wait on a client that did not ask for it. An old plugin would never answer, and
every lock command would then fail after the full wait.

### Node behaviour

`lockDoor`/`unlockDoor` return a promise. The node emits the event, then waits for the matching
`command_result`:

* `ok: true`: the invoke succeeds. `lockState` is still moved only by the plugin's `set_state`.
* `ok: false`: the invoke fails with Matter `Failure`, the status the other undeliverable lock paths
  already use (#423), and one log line carries `reason`.
* No result within **8 seconds**: the invoke fails with `Failure`, and one log line says the plugin did
  not answer.
* The plugin's socket closes while waiting: fail at once, same status.
* A result that arrives after the wait ended gets `accepted: false`. If it says `ok: true` the node logs
  that the controller was told "failed" for a command the plugin reports it then carried out.

Not delivered at all (no client attached) stays as #423 made it: fail immediately, no wait.

### Plugin behaviour

"Acted on" means `handler.dispatch` returned normally and reported neither "role does not define this"
nor a no-op reason. That is `ok: true`. Everything else is `ok: false` with a short reason: an exception,
a device that no longer exists, a role that cannot bridge the command, a no-op.

**A lock command that waited too long is not run.** The plugin records when the event arrived
(monotonic). When the command worker picks it up, if more than **5 seconds** have passed it does not
dispatch; it logs, and reports `ok: false, reason: "expired"`. The 3 seconds between the plugin's 5 and
the node's 8 are for the Indigo call itself. This is what stops a command queued behind a wedged device
from unlocking a door long after the controller gave up.

The result is sent from the event loop after the worker returns, and is not awaited by the worker.

### What the answer does and does not mean

`ok: true` means Indigo accepted the lock or unlock call. It does not mean the bolt moved:
`indigo.device.lock` returns before a Z-Wave lock has acted. The lock's real state still reaches the
controller only through `set_state`. This ADR removes "told done, never sent"; it does not add "confirmed
locked".

### Consequences

* Good, because a lock command the plugin could not hand to Indigo is now reported to the controller as
  failed, and one that expired in the queue is not run late.
* Good, because old and new plugins and nodes mix safely, with no forced upgrade.
* Bad, because the invoke is held open while the plugin works. Normally that is the time of one Indigo
  call; at worst 8 seconds.
* Bad, because one window remains: a dispatch that starts inside 5 seconds and whose Indigo call then
  blocks for more than about 3 seconds is reported as failed and may still complete. The late-result log
  line names it.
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

* Whether Apple Home, Alexa and Google wait 8 seconds for a lock invoke response, and what each shows on
  `Failure` after a delay. To be tried on the real lock before release.
* Whether a `set_state` for the same endpoint that arrives while its invoke is held open is applied
  without waiting for the invoke (matter.js transaction locks). The override writes no state, so it
  should be; the node suite must prove it.
* Whether matter.js imposes its own limit on a command handler's promise.

### Confirmation

Shared golden frames for the new `attach` argument, the `command` event with `commandId`, and
`command_result` with both answers, checked by both suites. Node tests: success, explicit failure,
timeout, socket closed while waiting, late result, an old client (no wait), `set_state` during the wait.
Plugin tests: each failure reason, the 5-second expiry (with a dispatcher that raises if called), no
result sent when no `commandId` came. Then a lock and unlock from Apple Home on the test rig, and one
forced failure.

## More Information

Issue #426. Builds on #423/#425 (no client attached) and BRIDGE_PROTOCOL §5. Needs a bridge node
release, then a pin bump; existing installs get the node through the plugin's update menu item.

## For AI agents
- DO: send `commandId` only to a client that sent `commandResults: true`, and only for the roles this ADR
  names.
- DO: answer every `command` that carries a `commandId`, including the ones not run.
- DON'T: run a lock command after its 5-second expiry, and DON'T move `lockState` from a
  `command_result`; only `set_state` does that.
- DON'T: make the node wait for other roles without a new decision.
