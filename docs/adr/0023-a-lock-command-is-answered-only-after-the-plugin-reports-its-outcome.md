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
  `commandResults: true`, the `command` event's `data` gains `"commandId": "<opaque string>"`. It begins
  with a random value chosen when the node process starts, so an id from one node process is never
  issued again by a later one.
* New request, plugin to node: `command_result` with
  `{"commandId": "<str>", "ok": <bool>, "reason": "<str, optional>"}`. The node answers
  `{"accepted": <bool>}`: `true` when it was still waiting for that id on that socket, `false` when it
  was not (already timed out, already answered, unknown, or sent out on another socket). `false` is not
  an error response. A malformed request gets `malformed_args` as usual.
* New request, plugin to node: `command_begin` with `{"commandId": "<str>"}`, sent immediately before
  the plugin runs the command. The node answers `{"accepted": <bool>}`: `true` only when it is still
  waiting for that id on that socket, no more than **5 seconds** have passed since it wrote the event,
  and it has not already accepted a begin for that id. Anything else is `false`, and is not an error
  response. The plugin treats every answer other than `accepted: true` as a refusal, including an error
  response such as `not_attached` from a socket that has been superseded.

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
* A `command_begin` is accepted only inside the first **5 seconds** of the wait, measured on the node's
  own clock from the moment it wrote the event to the moment it handles the `command_begin` (not the
  moment the frame was received: a begin that queued behind slower frames is judged when its turn
  comes). After that the node refuses it, and goes on waiting for
  the `ok: false` that follows. The node is the only party that knows whether the controller is still
  being made to wait, so it is the one that decides whether the command may still run.
* A result that arrives after the wait ended gets `accepted: false`. If the wait ended in failure and
  the result says `ok: true`, the node logs that the controller was told "failed" for a command the
  plugin reports it then carried out. A second result for an invoke that already succeeded is not logged
  that way.
* Two commands for the same lock may be in flight at once, each with its own id. The plugin's single
  worker runs them in arrival order.

Not delivered at all (no client attached) stays as #423 made it: fail immediately, no wait.

### Plugin behaviour

`ok: true` is sent only when `handler.dispatch` returned normally and reported neither "role does not
define this" nor a no-op reason. Everything else is `ok: false` with a short reason.

**Every `command` that carries a `commandId` is answered**, whichever path it leaves by: not exported, a
role that cannot bridge it, the bridge stopping, the device gone from Indigo, the device lookup raising,
the dispatch raising, a command the role does not define, a no-op, or permission refused. An exception
before `handler.dispatch` returns is `ok: false`; an exception after it returned normally does not
change `ok: true`. The answer is sent from the completion of the worker's future (or at once on the
event loop for a refusal decided there), not after the 30-second `COMMAND_TIMEOUT` wait, so a call that
returns late is still answered. The one case that cannot be answered is a `command` frame the plugin
cannot parse; the node's wait ends it.

**A lock command that carries a `commandId` is run only with the node's permission.** A `command`
without one (an old node, or a role this ADR does not name) is dispatched exactly as today, with no
`command_begin` and no `command_result`. Immediately before `handler.dispatch`, after
the device lookup, the command worker sends `command_begin` and waits up to **5 seconds** for the answer.
It dispatches only on `accepted: true`. Otherwise it does not dispatch; it logs, and reports `ok: false`
if it still can, with the reason that applies: `"refused"` (the node said no), `"no permission answer"`
(nothing came in time), or `"connection changed"`. The plugin has no clock that can permit a command;
its wait for the answer can only refuse.

The wait is as long as the node's permission window, not shorter, because a `command_begin` takes its
turn behind every earlier frame on the socket: an attach reconcile, an endpoint being added or removed,
a pairing request. A shorter wait would fail healthy lock commands around a plugin reload or an export
edit. It costs no safety, since the node refuses anything it handles after 5 seconds. If the answer
`accepted: true` arrives after the plugin stopped waiting, the plugin has already declined: it does not
dispatch, and its `ok: false` reaches the node after the begin and fails the invoke at once.

**The plugin records which connection each `command` arrived on**, and checks it is still the live one
before sending `command_begin`. A command from an earlier connection is never run and never asked about.
The client has no such identity today (one client object survives reconnects); this change adds it.
Together with the random start of the `commandId`, this is what stops a command queued before a node
restart from being run on the permission of a different command that the new node happens to be waiting
for.

The permission is asked of the node, rather than timed in the plugin, because the plugin cannot know two
things the node does: how long the event sat before the plugin read it, and whether the node has already
told the controller "failed" (its wait timed out, the socket closed or was superseded, the endpoint went,
the node is stopping). One question answers both. A plugin clock started on arrival would let through a
command that the plugin was slow to read, or one queued when the connection dropped and still young.

The 3 seconds between the node's 5 and its 8 are for the permission answer to travel back, the Indigo
call, and the result to travel out and take its turn on the socket; the Indigo call's share is "about 3
seconds" only when the socket is idle. This is what stops a command
queued behind a wedged device, or behind a long run of other commands in the single worker, from
unlocking a door after the controller gave up.

### What the answer does and does not mean

`ok: true` means the Indigo call returned without raising: `indigo.device.lock`/`unlock` for a lock, or
`turnOn`/`turnOff` for a device exported as a lock but driven as the relay it is. It says nothing about
the owning plugin, the radio or the bolt. The lock's real state still reaches the controller only through
`set_state`. This ADR removes "told done, never sent"; it does not add "confirmed locked".

### The two times, and the controller's own patience

The 8 and 5 seconds are both measured on the node; the plugin's wait for permission is set equal to
the 5 and moves with it. The driver "reported as failed, then not
run" also depends on a third clock nobody here controls: how long the controller itself waits for the
answer. matter.js imposes no limit on a handler's promise, but a controller may give up sooner than 8
seconds. If it gives up before the node's 5-second permission window closes, it can show a failure for
a command that still runs, and the node cannot see that happen.

So the measurement is a gate, not a footnote: before the node release that carries this, the wait is
tried on the test rig from Apple Home with a deliberately delayed answer. If a controller gives up sooner
than 8 seconds, both numbers are lowered together, keeping the permission window at least 3 seconds below
the node's wait and the node's wait below the controller's. Changing the two numbers on that evidence
does not need a new ADR; changing the rule does.

### Consequences

* Good, because a lock command the plugin could not hand to Indigo is now reported to the controller as
  failed, and one the node has stopped waiting for is not run late.
* Good, because old and new plugins and nodes mix safely, with no forced upgrade.
* Bad, because the invoke is held open while the plugin works. Normally that is the time of one Indigo
  call; at worst 8 seconds.
* Bad, because every lock command costs one more round trip on the local socket before it runs.
* Bad, because one window remains. From the moment the node grants permission, anything that ends its
  wait early is reported as failed while the Indigo call may still complete: the 8 seconds running out
  (an Indigo call that blocks for more than about 3, or a result held behind slower frames on its
  socket, such as a re-attach reconcile), the socket closing or being superseded, the
  endpoint being removed or recreated (including by the plugin itself), or the node stopping. The
  late-result log line names the cases where the connection survives; nothing can name the others.
* Bad, because a wedged node now holds the single command worker for up to 5 seconds per lock command.
* Bad, because a controller less patient than the permission window reopens the fault, unseen by the node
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
`command_begin` and `command_result` with both answers each, checked by both suites. BRIDGE_PROTOCOL §3
(new `command_begin` and `command_result`),
§3.1 and §5 are updated in the same change, including §5's sentence that no such frame exists.

Node tests: success; explicit failure; timeout; socket closed while waiting; a new client attaching while
a wait is pending; an old client attaching after a new one (no `commandId`, no wait); endpoint removed
during the wait; two lock commands for one endpoint in flight; a late result after a failed wait (logged) and a
duplicate result after a success (not logged as a failure); a `command_begin` inside
5 seconds (accepted), after 5 seconds, after the wait ended, repeated, and on another socket (all
refused); a begin received inside 5 seconds but handled after them, behind a slow request (refused); a
begin accepted and then `ok: false` (the invoke fails at once); ids from two node processes differ; and
a `set_state` for the
lock sent BEFORE its `command_result`, which must apply at once and not delay the result.

Plugin tests: one per exit path listed above; the device lookup raising; a dispatch that returns after
`COMMAND_TIMEOUT` still answers; a lock command with no `commandId` is dispatched with no
`command_begin`; with a dispatcher that raises if called: permission refused, an error
response, no answer to `command_begin` in time, `accepted: true` arriving after the wait ended (and
`ok: false` is then sent), and a command that arrived on an earlier connection (no `command_begin` sent
at all); each refusal carries its own reason;
the `command_begin` is sent after the device lookup; no result sent when no `commandId` came.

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
- DO: check, before `command_begin`, that the command arrived on the connection that is live now.
- DO: judge the 5 seconds when the node handles the `command_begin`, not when the frame arrived.
- DON'T: run a command that carries a `commandId` without an accepted `command_begin`, DON'T add a
  plugin-side clock that can permit one, DON'T shorten the plugin's wait below the node's window, and
  DON'T move `lockState` from a `command_result`; only
  `set_state` does that.
- DON'T: make the node wait for other roles without a new decision.
