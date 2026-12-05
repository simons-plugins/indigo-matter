/**
 * The live bridged-endpoint set: create, update, remove, and the §3.1 reconcile.
 *
 * Split out of `node.ts` so that module stays what it is — the Matter *node*
 * (identity, commissioning, fabrics) — while this one owns the *children*.
 * Both are matter.js-coupled; the protocol layer reaches them only through
 * `BridgeFacade`.
 */

import type { Endpoint } from "@matter/main";
import { BridgedDeviceBasicInformationServer } from "@matter/main/behaviors/bridged-device-basic-information";

import {
    applyCtBoundsUpdate,
    hasWiredPowerSource,
    publishPowerSourceEndpointList,
    applyLabel,
    applyReachable,
    applyStates,
    clearLeftoverCountdown,
    type BridgedIdentity,
    createEndpoint,
    isSupportedRole,
    readCountdown,
    UNSUPPORTED_ROLE_DETAILS,
    watchCommands,
    zeroStaleOnTime,
    type CountdownHooks,
} from "./endpoints.js";
import {
    COUNTDOWN_LOST_REASON,
    type CommandEventData,
    STATE_NOT_APPLIED_PHRASE,
    describeError,
    describeErrorWithStack,
    type EndpointSpec,
    type EndpointSummary,
    ErrorCode,
    type ErrorCodeValue,
    FAILED_ENDPOINT_WARNING_PREFIX,
    type FailedEndpoint,
    FailureStage,
    type FailureStageValue,
    ProtocolError,
    type RemoveResult,
    type RoleValue,
    supersedes,
    type UpsertResult,
} from "./protocol.js";
import { type LiveComposition, planReconcile } from "./reconcile.js";

/**
 * PRD §5.3: bulk removals are paced so controllers see one subscription update
 * each rather than a burst they may coalesce or drop.
 */
export const REMOVAL_PACING_MS = 100;

/** A countdown cannot exceed 0xFFFE tenths of a second (OnWithTimedOff's `OnTime`). */
const MAX_COUNTDOWN_MS = 0xfffe * 100;
/** How far a tick-by-tick `onTime` may sit from the recorded deadline before it is a real change. */
const TICK_TOLERANCE_MS = 500;

interface LiveEndpoint {
    endpoint: Endpoint;
    role: RoleValue;
    /**
     * The label this endpoint currently publishes. Held here rather than read
     * back off the cluster because it is persisted to `endpoint-map.json` on
     * every drift check (issue #141), and that must not cost a matter.js state
     * read per endpoint per reconcile.
     */
    label: string;
    /**
     * Whether this LIVE endpoint was built with PowerSource (issue #220). Set
     * once at {@link EndpointRegistry.create} from `spec.battery` and never
     * flipped false afterwards — the cluster set is monotonic (§4.1) — so this
     * mirrors what the Matter tree actually holds, not the most recent spec.
     */
    battery: boolean;
    /**
     * Issue #380 — whether this live endpoint was built with the WIRED
     * PowerSource (a smoke/CO alarm with no battery). Derived once at
     * {@link EndpointRegistry.build} from role + battery; never flipped.
     */
    wired: boolean;
    /**
     * Issue #380 — set when a restored alarm's ConfigurationVersion bump FAILED
     * (see {@link EndpointRegistry.noteWiredPowerSourceAdded}). While set the
     * endpoint is not offered to the endpoint map as wired, so no marker is
     * written and the next start retries the bump. Lives and dies with the
     * live entry.
     */
    wiredUnmarked?: true;
    /**
     * Issue #240 — the accessory identity this live endpoint was built with
     * (`Endpoint.id`/`UniqueID`/`SerialNumber`). Held here rather than
     * re-derived because a role-changed or migrated identity is no longer a
     * pure function of `indigoDeviceId` — see {@link EndpointSpec.publishedAs}.
     */
    publishedAs: string;
    /** Reassigned when a failed close forces the listeners to be restored. */
    unwatch: () => void;
    /**
     * True when this endpoint's command watcher could not be (re-)wired: it is published and tracked,
     * but taps on it reach nobody. Set by {@link EndpointRegistry.rewatchUnder} before it tries, cleared
     * on success; every reconcile and `upsert_endpoint` that touches the endpoint re-wires it first, and
     * until then the failure list carries an entry for it ({@link EndpointRegistry.noteUnwired}).
     */
    unwired?: boolean;
}

/** What `endpoint-map.json` needs to know about one live endpoint (issue #141). */
export interface EndpointIdentity {
    indigoDeviceId: number;
    endpointNumber: number;
    role: RoleValue;
    label: string;
    /** Issue #220 — surfaced so `endpoint-map.json` can record it add-only. */
    battery: boolean;
    /** Issue #380 — surfaced so `endpoint-map.json` can record `powerSource: "wired"` add-only. */
    wired: boolean;
    /** Issues #219/#240 — the accessory identity this endpoint is live under. */
    publishedAs: string;
}

/**
 * #203 — where the registry keeps each endpoint's timed-on countdown marker,
 * keyed on the published identity. {@link CountdownStore} (`countdowns.json`, its
 * own file beside the endpoint map, written atomically) is the real one; the
 * registry falls back to an in-memory one when none is given.
 */
export interface CountdownMarkers {
    countdownDeadline(uniqueId: string): number | undefined;
    /** False when the deadline is unusable (non-finite or not positive) and so was not recorded. */
    setCountdown(uniqueId: string, deadlineMs: number): boolean;
    clearCountdown(uniqueId: string): void;
}

class MemoryCountdownMarkers implements CountdownMarkers {
    readonly #deadlines = new Map<string, number>();
    countdownDeadline(uniqueId: string): number | undefined {
        return this.#deadlines.get(uniqueId);
    }
    setCountdown(uniqueId: string, deadlineMs: number): boolean {
        this.#deadlines.set(uniqueId, deadlineMs);
        return true;
    }
    clearCountdown(uniqueId: string): void {
        this.#deadlines.delete(uniqueId);
    }
}

export interface EndpointRegistryOptions {
    /** #203 — durable countdown markers. Defaults to an in-memory set (tests). */
    countdowns?: CountdownMarkers;
    /** #203 — wall clock, injectable for tests. Defaults to `Date.now`. */
    now?: () => number;
    /**
     * #203 — raise (`message`) or withdraw (`undefined`) a §4.3 warning, keyed.
     * The node's own log is stdout under launchd, so a recovery that failed has
     * to reach the plugin through the `warnings` channel to be seen at all.
     */
    warn?: (key: string, message: string | undefined) => void;
    /** The aggregator every bridged child is added to. */
    aggregator: Endpoint;
    /** Sink for §5 `command` events. `false` = delivered to nobody (#423); see `endpoints.ts` `emitCommand`. */
    emit: (data: CommandEventData) => void | boolean;
    log?: (message: string) => void;
    /**
     * The identity fields every child's Bridged Device Basic Information carries
     * — vendor, product, hardware and software versions. Bridge-wide, not
     * per-device: Indigo does not know who made a relay.
     */
    bridgeIdentity: BridgedIdentity;
    /** Injectable so the pacing test does not take a real 100ms per removal. */
    removalPacingMs?: number;
    /**
     * Called once per add/remove batch so the caller can bump
     * `ConfigurationVersion`. Optional because the pure-registry tests have no
     * root node to bump.
     */
    onConfigurationChange?: () => Promise<void>;
}

export class EndpointRegistry {
    readonly #live = new Map<number, LiveEndpoint>();
    readonly #log: (message: string) => void;
    readonly #pacingMs: number;
    readonly #markers: CountdownMarkers;
    readonly #now: () => number;
    /** #203 — one plain timer per published identity whose lost countdown ends in the future. */
    readonly #pendingOffs = new Map<string, NodeJS.Timeout>();
    /** Identities whose off was sent this process and is not yet confirmed — a second send is a retry. */
    readonly #sentOffs = new Set<string>();
    /** Tail of the mutation chain — see {@link serialize}. */
    #queue: Promise<void> = Promise.resolve();
    /**
     * Names of the mutations on the chain, head first. Pushed *synchronously*
     * on the way in, because the whole point is to notice a second caller that
     * arrived before the first one's continuation has even been scheduled —
     * a flag set inside the queued callback would still read "idle" then.
     */
    readonly #waiting: string[] = [];
    /**
     * #379 — the operations the last reconcile could not apply, keyed on the accessory
     * identity (`publishedAs`) each was about. CURRENT, not historical, and memory only: a
     * reconcile that reaches mutation replaces it, `upsert_endpoint` sets or clears the entry
     * of the identity it touched, `remove_endpoint` clears the entries of the device it
     * removed. Each entry also raises a `warnings` line for a plugin that does not read the
     * structured list ({@link recordFailure}).
     */
    readonly #failures = new Map<string, FailedEndpoint>();
    /**
     * For an entry that {@link noteUnwired} rendered: the earliest NON-unwired reason it was built from
     * (`base`) and the exact text it wrote (`text`), so a repeat is idempotent (never chained, never a
     * warning re-raised) and a genuinely new failure for the same identity can be told apart.
     */
    readonly #unwiredRendered = new Map<string, { base: string | undefined; text: string }>();

    constructor(private readonly options: EndpointRegistryOptions) {
        this.#log = options.log ?? (() => {});
        this.#pacingMs = options.removalPacingMs ?? REMOVAL_PACING_MS;
        this.#markers = options.countdowns ?? new MemoryCountdownMarkers();
        this.#now = options.now ?? Date.now;
    }

    /**
     * Run one mutation with the registry to itself.
     *
     * Every mutating entry point goes through here, because two of them running
     * at once share both `#live` and the aggregator and neither is transactional.
     * The case that forced it is not exotic: a plugin crash leaves a half-open
     * socket, launchd restarts the plugin, and the new process `attach`es on a
     * *new* socket while the incumbent's reconcile is still mid-flight — and a
     * reconcile that paces bulk removals (PRD §5.3, ~100ms each) holds the
     * registry for seconds. Without this, the second reconcile plans its diff
     * from a snapshot the first is still mutating underneath it, and the two
     * interleave into a live set that matches neither request.
     *
     * A plain promise chain rather than a lock class: there is exactly one
     * critical section (the whole registry), so ordering is the only thing to
     * decide, and FIFO is what §1's in-receipt-order guarantee already promises
     * the plugin.
     */
    private serialize<T>(what: string, run: () => Promise<T>): Promise<T> {
        const ahead = this.#waiting[0];
        if (ahead !== undefined) {
            // Loud on purpose: this is the plugin-crash-restart window, and it
            // is the only explanation for an attach that appears to hang.
            this.#log(`${what} is waiting for an unfinished ${ahead} to release the registry`);
        }
        this.#waiting.push(what);
        const result = this.#queue.then(async () => {
            try {
                return await run();
            } finally {
                this.#waiting.shift();
            }
        });
        // The chain must never be left rejected, or one refusal would poison
        // every command behind it. The caller still gets the rejection.
        this.#queue = result.then(
            () => undefined,
            () => undefined,
        );
        return result;
    }

    /** §4.3 `StatusReport.endpoints`, in device-id order for a stable readout. */
    summaries(): EndpointSummary[] {
        return [...this.#live.entries()]
            .map(([indigoDeviceId, live]) => ({
                indigoDeviceId,
                endpointNumber: Number(live.endpoint.number),
                role: live.role,
                publishedAs: live.publishedAs,
            }))
            .sort((a, b) => a.indigoDeviceId - b.indigoDeviceId);
    }

    get size(): number {
        return this.#live.size;
    }

    /** §4.3 `StatusReport.failedEndpoints`, in device-id then identity order for a stable readout. */
    failedEndpoints(): FailedEndpoint[] {
        return [...this.#failures.values()].sort(
            (a, b) => a.indigoDeviceId - b.indigoDeviceId || a.publishedAs.localeCompare(b.publishedAs),
        );
    }

    private static failureWarningKey(publishedAs: string): string {
        return `export-failed:${publishedAs}`;
    }

    /**
     * Note that one operation on one accessory IDENTITY failed at `stage`, and
     * say so in the node log (with the stack — the wire `reason` has none) and
     * on the `warnings` channel.
     *
     * Failures are per identity, never per device (issue #379 review): a device
     * can have several (a migrate onto an exported device whose old identity
     * will not close fails twice, once per identity), and the fields describe the
     * identity the operation was ABOUT — `about` — not whatever happens to be
     * live under the same device id. `live` is whether the node still publishes
     * that identity, under any device (or `liveOverride`, for an endpoint that is
     * published but no longer tracked). A later failure for the SAME identity
     * replaces the earlier one; nothing else is touched.
     */
    private recordFailure(
        about: { indigoDeviceId: number; label: string; role: RoleValue; publishedAs: string },
        stage: FailureStageValue,
        error: unknown,
        liveOverride?: boolean,
    ): void {
        const code: ErrorCodeValue = error instanceof ProtocolError ? error.code : ErrorCode.internal;
        const entry: FailedEndpoint = {
            indigoDeviceId: about.indigoDeviceId,
            label: about.label,
            role: about.role,
            publishedAs: about.publishedAs,
            stage,
            live: liveOverride ?? this.deviceIdFor(about.publishedAs) !== undefined,
            code,
            reason: describeError(error),
        };
        this.#failures.set(about.publishedAs, entry);
        this.#log(
            `Accessory ${entry.publishedAs} (device ${entry.indigoDeviceId}, ${entry.role}) failed at stage ${stage} ` +
                `(${entry.live ? "still published" : "not published"}): ${describeErrorWithStack(error)}`,
        );
        this.options.warn?.(
            EndpointRegistry.failureWarningKey(entry.publishedAs),
            `${FAILED_ENDPOINT_WARNING_PREFIX} ${entry.indigoDeviceId} (${entry.label}) at stage ${stage}: ${entry.reason}`,
        );
    }

    private clearFailure(publishedAs: string): void {
        this.#unwiredRendered.delete(publishedAs);
        if (this.#failures.delete(publishedAs)) {
            this.options.warn?.(EndpointRegistry.failureWarningKey(publishedAs), undefined);
        }
    }

    /** Clear every entry that was about `indigoDeviceId`, or about the identity `publishedAs` when given. */
    private clearFailuresFor(indigoDeviceId: number, publishedAs?: string): void {
        for (const entry of [...this.#failures.values()]) {
            if (entry.indigoDeviceId === indigoDeviceId || entry.publishedAs === publishedAs) {
                this.clearFailure(entry.publishedAs);
            }
        }
    }

    /**
     * Why the whole bridge, rather than one device, cannot take endpoints — or
     * `undefined` when it can. The aggregator being destroyed, crashed or not yet
     * ready (matter.js 0.18 `EndpointLifecycle.isGone`/`isReady`) means every
     * device would fail one by one, which must not read as N broken devices.
     */
    private bridgeProblem(): string | undefined {
        const { lifecycle } = this.options.aggregator;
        if (lifecycle.isGone) {
            return "the aggregator endpoint is gone (destroyed, being destroyed or crashed)";
        }
        if (!lifecycle.isReady) {
            return "the aggregator endpoint is not ready";
        }
        return undefined;
    }

    /** Teardown-failure message: the original error with the failed cleanup appended, so `reason` carries both. */
    private withCleanupFailure(error: unknown, cleanupError: unknown, what: string): unknown {
        this.#log(`Cleanup after a failed add: could not ${what}: ${describeErrorWithStack(cleanupError)}`);
        const message = `${describeError(error)} (and then ${what} failed: ${describeError(cleanupError)})`;
        return error instanceof ProtocolError ? new ProtocolError(error.code, message) : new Error(message);
    }

    /**
     * Everything `endpoint-map.json` records about the live set (issue #141).
     *
     * Separate from {@link summaries} on purpose: that is the §4.3 wire shape
     * and adding `label` to it would change the protocol for the benefit of a
     * local file. Same order, for a stable readout.
     */
    identities(): EndpointIdentity[] {
        return [...this.#live.entries()]
            .map(([indigoDeviceId, live]) => ({
                indigoDeviceId,
                endpointNumber: Number(live.endpoint.number),
                role: live.role,
                label: live.label,
                battery: live.battery,
                wired: live.wired && live.wiredUnmarked !== true,
                publishedAs: live.publishedAs,
            }))
            .sort((a, b) => a.indigoDeviceId - b.indigoDeviceId);
    }

    /**
     * Issue #141 — rebuild the last-known endpoint set before the node goes
     * online, from the persisted map rather than from the plugin.
     *
     * **The node must never be online-and-empty.** A bridge that comes up with
     * a childless aggregator and waits for the plugin tells every paired
     * ecosystem that every accessory has gone; Apple re-adds them as new
     * arrivals seconds later, in the bridge's own room, with metadata the user
     * can no longer edit. Restoring here closes that window: the endpoints are
     * present from the first moment a controller can read `PartsList`.
     *
     * Everything here is the ordinary {@link create} path — same
     * `createEndpoint`, same `Endpoint.id`, so matter.js hands back the same
     * persisted number. What is different is only that the specs come from disk
     * and carry `reachable: false`, because nothing has confirmed any state
     * yet.
     *
     * **A failure restores what it can and says what it could not.** These
     * specs come from a file, and one unusable entry must not cost the user
     * every other accessory: serving four of five and naming the fifth is
     * strictly better than serving none, which is the bug being fixed.
     */
    async restore(specs: readonly EndpointSpec[]): Promise<number> {
        return this.serialize("restore", async () => {
            let restored = 0;
            for (const spec of specs) {
                try {
                    // `restoring`: this is the SAME endpoint coming back, so a
                    // countdown marker it carries must survive (#203).
                    await this.create(spec, true);
                    restored += 1;
                } catch (error) {
                    this.#log(
                        `Could not restore endpoint ${spec.indigoDeviceId} (${spec.role}) from the ` +
                            `endpoint map; it will be created when the plugin attaches: ` +
                            describeErrorWithStack(error),
                    );
                }
            }
            return restored;
        });
    }

    /**
     * Issue #380 — one ConfigurationVersion bump for each LIVE alarm in
     * `publishedAs` whose wired PowerSource is new to it: an alarm an earlier
     * bridge published without one and the boot-time restore has just rebuilt
     * with it (same endpoint number, so no `PartsList` change says anything
     * happened). The bridged accessory's OWN version is bumped, like
     * {@link applyCtBoundsUpdate} — the change is to this accessory's clusters
     * — and matter.js moves the root's with it. Best-effort, like
     * {@link noteConfigurationChange}: a hint to controllers must not fail a
     * start. Returns the identities that WERE bumped (the only ones the caller
     * may record as done) and how many failed; a failed one is left unmarked,
     * so no marker is written for it and the next start tries again.
     */
    async noteWiredPowerSourceAdded(
        publishedAs: readonly string[],
    ): Promise<{ bumped: string[]; failed: number }> {
        return this.serialize("wired power source added", async () => {
            const bumped: string[] = [];
            let failed = 0;
            for (const [indigoDeviceId, live] of this.#live) {
                if (!live.wired || !publishedAs.includes(live.publishedAs)) {
                    continue;
                }
                try {
                    await live.endpoint.act(agent =>
                        agent.get(BridgedDeviceBasicInformationServer).increaseConfigurationVersion(),
                    );
                    bumped.push(live.publishedAs);
                } catch (error) {
                    failed += 1;
                    live.wiredUnmarked = true;
                    this.#log(
                        `Could not bump ConfigurationVersion for endpoint ${indigoDeviceId} after it gained ` +
                            `its wired PowerSource: ${describeError(error)}`,
                    );
                }
            }
            return { bumped, failed };
        });
    }

    /**
     * The live role+battery of every published identity — what the reconcile
     * planner diffs (issues #219/#240).
     *
     * Keyed on `publishedAs`, not `indigoDeviceId`: `#live` itself stays keyed
     * on device id below (the wire keys every command that way, and one device
     * drives at most one live endpoint), so this is a per-call reprojection
     * rather than a second index to keep in sync.
     */
    liveComposition(): Map<string, LiveComposition> {
        return new Map(
            [...this.#live.entries()].map(([indigoDeviceId, live]) => [
                live.publishedAs,
                { indigoDeviceId, role: live.role, battery: live.battery },
            ]),
        );
    }

    /**
     * Resolve a published identity back to the device id driving it (issues
     * #219/#240) — `plan.remove` entries arrive as `publishedAs`, but
     * `closeOne`/`removeMany` operate on `#live`, which stays keyed on device
     * id. A linear scan: the live set is a handful of exports, not a hot path.
     */
    private deviceIdFor(publishedAs: string): number | undefined {
        for (const [indigoDeviceId, live] of this.#live) {
            if (live.publishedAs === publishedAs) {
                return indigoDeviceId;
            }
        }
        return undefined;
    }

    /**
     * §3.1: full reconcile against the desired set.
     *
     * Refusals that can be decided from the plan alone — an unsupported role,
     * `mass_removal_refused`, a rekey whose source is not live (or is claimed by
     * two rekeys) — are thrown before anything is touched: those are gates, and a
     * gate that half-applies is not a gate.
     *
     * Once mutation starts there is no such promise, and no transaction either:
     * matter.js gives us none across several `add`/`close` calls. So every step
     * catches its OWN failure, records it ({@link failedEndpoints}, issue #379)
     * and carries on, and the reconcile RESOLVES. One bad device must not stop
     * the others being applied, and must not turn an attach that exported
     * everything else into a refusal that leaves the plugin unattached. What we
     * owe the plugin is an honest account, which is that list.
     */
    async reconcile(desired: readonly EndpointSpec[], replaceAll: boolean): Promise<void> {
        return this.serialize("reconcile", () => this.reconcileNow(desired, replaceAll));
    }

    /**
     * #203 — end every countdown a node restart lost. Called by the attach
     * handler AFTER the attach response is on the wire (never inside
     * {@link reconcile}), for two reasons: a command emitted with nobody
     * attached is dropped, and one emitted during the attach request reaches
     * a plugin that has not finished attaching, so Indigo's confirming state
     * push would be discarded. Still serialised with every other mutation.
     *
     * **Stranded means a countdown was started AND lost — read from a marker,
     * not inferred.** matter.js persists `onTime` on every tick but its timer
     * is in-memory, so after a restart the lamp reads on with a countdown
     * nothing will finish. `onTime > 0` alone is NOT evidence of that: a
     * controller may write the attribute, and a write never starts a timer.
     * So the sweep acts only on an endpoint that has a countdown marker (a
     * wall-clock deadline written when an `OnWithTimedOff` really started the
     * timer), reads on, and has no timer running:
     *
     * * deadline passed: send the off now;
     * * deadline ahead: send it when it comes (a plain timer; matter.js's own
     *   countdown is deliberately not restarted);
     * * nothing is zeroed and no marker is cleared by the sweep itself. They clear when Indigo
     *   CONFIRMS the off (`applyIndigoOnOff(false)` → `super.off()`) — or, as before, when the
     *   countdown ends naturally or an ecosystem turns it off (`off()`), which with the plugin
     *   detached drops that off and leaves the device on (fails toward on) — so
     *   an off the plugin never executed stays stranded and goes out again at
     *   the next attach.
     *
     * A plugin-only reattach while the timer still runs is skipped by the
     * timer check; an attach that says "off" has already ended the countdown.
     *
     * **Known limitation, accepted:** if the user turned the device off and on
     * again in Indigo while the node was down, the attach reads "on" with the
     * marker still set, and the off is sent to a lamp deliberately turned on.
     *
     * Best-effort per endpoint: a failure goes on the §4.3 warnings channel and
     * the node log, the sweep moves on, and the next attach retries.
     */
    async sweepCountdowns(): Promise<void> {
        return this.serialize("countdown sweep", async () => {
            for (const [indigoDeviceId, live] of [...this.#live]) {
                await this.sweepOne(indigoDeviceId, live, false);
            }
        });
    }

    /** One endpoint's share of {@link sweepCountdowns}; `due` is the deadline timer firing (no clock check). */
    private async sweepOne(indigoDeviceId: number, live: LiveEndpoint, due: boolean): Promise<void> {
        const key = `countdown:${live.publishedAs}`;
        try {
            const reading = await readCountdown(live.endpoint);
            if (reading === undefined) {
                return;
            }
            let deadline = this.#markers.countdownDeadline(live.publishedAs);
            if (deadline !== undefined && (!Number.isFinite(deadline) || deadline - this.#now() > MAX_COUNTDOWN_MS)) {
                // No countdown lasts this long, so the file or the clock that wrote it is wrong. Acting on it
                // would overflow setTimeout (~24.8 days) into an immediate off, so it is discarded instead.
                this.#log(
                    `Endpoint ${indigoDeviceId}: a recorded countdown deadline ${deadline} is implausible (more than ` +
                        `${MAX_COUNTDOWN_MS / 1000}s ahead) — discarded, nothing is turned off (#203)`,
                );
                this.clearMarker(live.publishedAs);
                deadline = undefined;
            }
            if (!reading.onOff) {
                if (reading.timerRunning) {
                    return; // an ecosystem countdown Indigo has not confirmed yet: leave it alone
                }
                const cleared = await clearLeftoverCountdown(live.endpoint);
                if (cleared !== undefined) {
                    this.#log(
                        `Endpoint ${indigoDeviceId}: cleared a leftover onTime of ${cleared / 10}s on an endpoint ` +
                            "that reads off — no countdown was running (#203)",
                    );
                }
                if (deadline !== undefined) {
                    this.clearMarker(live.publishedAs);
                }
            } else if (deadline !== undefined && !reading.timerRunning) {
                const remaining = due ? 0 : deadline - this.#now();
                if (remaining > 0) {
                    this.scheduleOff(live.publishedAs, remaining);
                    this.#log(
                        `Endpoint ${indigoDeviceId}: a timed-on countdown was lost across a restart with ` +
                            `${Math.round(remaining / 100) / 10}s still to run — the device will be turned off then (#203)`,
                    );
                } else {
                    this.cancelPendingOff(live.publishedAs);
                    const retry = this.#sentOffs.has(live.publishedAs);
                    this.#sentOffs.add(live.publishedAs);
                    this.#log(
                        `Endpoint ${indigoDeviceId}: a timed-on countdown was lost across a restart — ` +
                            `${retry ? "retrying the off Indigo has not confirmed" : "telling Indigo to turn the device off"} ` +
                            "(#203); it stays stranded, and is re-sent at the next attach, until Indigo confirms",
                    );
                    this.options.emit({
                        indigoDeviceId,
                        command: "onOff",
                        args: { value: false, reason: COUNTDOWN_LOST_REASON },
                    });
                }
            }
            this.options.warn?.(key, undefined);
        } catch (error) {
            const message =
                `device ${indigoDeviceId}: could not end its timed-on countdown lost across a bridge node ` +
                `restart (${describeError(error)}); it will be retried at the next attach`;
            this.#log(`Endpoint ${indigoDeviceId}: ${message} (#203)`);
            this.options.warn?.(key, message);
        }
    }

    private scheduleOff(publishedAs: string, remainingMs: number): void {
        this.cancelPendingOff(publishedAs);
        const timer = setTimeout(() => {
            this.#pendingOffs.delete(publishedAs);
            this.serialize("countdown deadline", async () => {
                const indigoDeviceId = this.deviceIdFor(publishedAs);
                const live = indigoDeviceId === undefined ? undefined : this.#live.get(indigoDeviceId);
                if (indigoDeviceId !== undefined && live !== undefined) {
                    await this.sweepOne(indigoDeviceId, live, true);
                }
            }).catch(error => this.#log(`countdown deadline for ${publishedAs} failed: ${describeError(error)}`));
        }, remainingMs);
        timer.unref?.();
        this.#pendingOffs.set(publishedAs, timer);
    }

    private cancelPendingOff(publishedAs: string): void {
        const timer = this.#pendingOffs.get(publishedAs);
        if (timer !== undefined) {
            clearTimeout(timer);
            this.#pendingOffs.delete(publishedAs);
        }
    }

    private clearMarker(publishedAs: string): void {
        this.#sentOffs.delete(publishedAs);
        this.#markers.clearCountdown(publishedAs);
        this.cancelPendingOff(publishedAs);
    }

    /** What a behaviour calls to record or end its countdown marker (#203). */
    private countdownHooksFor(publishedAs: string, indigoDeviceId: number): CountdownHooks {
        return {
            mark: remainingMs => {
                if (!this.#markers.setCountdown(publishedAs, this.#now() + remainingMs)) {
                    this.#log(
                        `Endpoint ${indigoDeviceId}: a timed-on countdown started but its end time could not be recorded ` +
                            "(unusable deadline), so a node restart could not recover it (#203)",
                    );
                }
            },
            clear: () => this.clearMarker(publishedAs),
            sync: remainingMs => {
                const current = this.#markers.countdownDeadline(publishedAs);
                if (current === undefined) {
                    return; // only follows a marker that exists; starting one is `mark`'s job
                }
                if (remainingMs === undefined) {
                    this.clearMarker(publishedAs);
                    return;
                }
                const target = this.#now() + remainingMs;
                if (Math.abs(target - current) > TICK_TOLERANCE_MS) {
                    this.#markers.setCountdown(publishedAs, target);
                    this.cancelPendingOff(publishedAs);
                }
            },
        };
    }

    private async reconcileNow(desired: readonly EndpointSpec[], replaceAll: boolean): Promise<void> {
        for (const spec of desired) {
            this.assertSupported(spec.role);
        }
        const live = this.liveComposition();
        const plan = planReconcile(live, desired, replaceAll);

        // Issue #240 — a removed identity whose `indigoDeviceId` also
        // appears in `plan.create` is one device changing which identity it
        // publishes, planned as removal+create rather than an in-place recreate
        // (`reconcile.ts`'s `planReconcile`). Logged before anything mutates so
        // the "why" is on record even if a later step fails.
        //
        // TWO different things have that shape, and they must not share a
        // sentence. `supersedes()` is the same narrow test `node.ts` uses to
        // decide whether to write `supersededBy`: only a LATER GENERATION of
        // the same identity retires the old one for good. Anything else with
        // this shape leaves an ORDINARY orphan behind — so saying "retired …
        // never reused" about it would be flatly wrong, and its "role X → X"
        // would make the line read as a role change that had not happened.
        const createdByDeviceId = new Map(plan.create.map(spec => [spec.indigoDeviceId, spec]));
        for (const oldPublishedAs of plan.remove) {
            const old = live.get(oldPublishedAs);
            const created = old !== undefined ? createdByDeviceId.get(old.indigoDeviceId) : undefined;
            if (old === undefined || created === undefined) {
                continue;
            }
            const liveEndpoint = this.#live.get(old.indigoDeviceId);
            const number = liveEndpoint !== undefined ? Number(liveEndpoint.endpoint.number) : "?";
            if (supersedes(oldPublishedAs, created.publishedAs)) {
                this.#log(
                    `Superseding endpoint ${old.indigoDeviceId}: role ${old.role} → ${created.role}. Accessory ` +
                        `identity ${oldPublishedAs} (number ${number}) is being retired and ${created.publishedAs} ` +
                        "published in its place, so controllers process a removal and an addition rather than an " +
                        "in-place device-type change (issue #240). The retired number is never reused.",
                );
            } else {
                this.#log(
                    `Endpoint ${old.indigoDeviceId} is moving from accessory identity ${oldPublishedAs} ` +
                        `(number ${number}) to ${created.publishedAs}: controllers process a removal and an ` +
                        "addition. This is NOT a supersession — the identity it is leaving is an ordinary " +
                        "left-behind accessory, and its number is kept for it.",
                );
            }
        }

        for (const spec of plan.recreate) {
            // §4.1 rejects a role change through `upsert_endpoint`; attach is the
            // reconcile path and does it the only way Matter allows for an
            // identity that keeps its `publishedAs`. A supersede (a role change
            // that DID bump the generation) never reaches this loop — it is a
            // remove+create pair, logged above — so everything left here is
            // either a battery gain or the pre-#240 version-skew fallback
            // (PR5 design §1.3: an older plugin that never bumps the generation).
            const existing = live.get(spec.publishedAs);
            if (existing !== undefined && existing.role === spec.role) {
                this.#log(
                    `Recreating endpoint ${spec.indigoDeviceId}: gained a battery (PowerSource can only be ` +
                        "declared at construction; the accessory's name/room MAY not survive in every ecosystem)",
                );
            } else {
                this.#log(
                    `Recreating endpoint ${spec.indigoDeviceId} in place: role changed but the plugin asked ` +
                        `for the same accessory identity ${spec.publishedAs}, so this is the pre-#240 path — ` +
                        "Apple Home may need a home-hub restart (docs/MATTER.md).",
                );
            }
        }

        const removedDeviceIds: number[] = [];
        for (const publishedAs of plan.remove) {
            const indigoDeviceId = this.deviceIdFor(publishedAs);
            if (indigoDeviceId === undefined) {
                // `plan.remove` comes from `liveComposition()`, which is built
                // from `#live` — so a key that resolves to nothing means the
                // two disagree, and the accessory the plugin asked to remove
                // is about to stay in every paired ecosystem. A `.filter()`
                // dropped it without a word; the removal count downstream then
                // looks correct, which is the worst possible shape for this.
                this.#log(
                    `Cannot remove accessory identity ${publishedAs}: no live endpoint is publishing it. ` +
                        "It is NOT being removed from any paired ecosystem — the live set and the endpoint " +
                        "map disagree about who publishes it.",
                );
                continue;
            }
            removedDeviceIds.push(indigoDeviceId);
        }
        // Issue #246 — resolved via `deviceIdFor(spec.publishedAs)`, NOT
        // `spec.indigoDeviceId`. A plain `recreate` (role/battery change,
        // driving device unchanged) has the two agree, but the pre-#240 skew
        // fallback above also covers a device-id change COMBINED with a role
        // or battery change (`planReconcile` refuses the pure rekey shape for
        // those, falling back here instead) — and for that spec, `spec`'s own
        // device id is the NEW driver, not the live one that must be closed.
        // Using it directly would leave the true live endpoint behind,
        // untouched and unremovable, while `create()` below fails trying to
        // `add()` a second endpoint at the same `Endpoint.id`.
        const recreateOldIds = plan.recreate.map(spec => this.deviceIdFor(spec.publishedAs)!);
        const removals = [
            ...removedDeviceIds,
            // The live snapshot `plan` was built from guarantees a hit here —
            // `spec.publishedAs` was live (that is why it is a `recreate`, not
            // a `create`) and nothing has mutated `#live` yet.
            ...recreateOldIds,
        ];

        // Issue #379 — every rekey's source is checked against the live map
        // BEFORE anything is mutated, so a disagreement is a whole-attach
        // failure that leaves the registry untouched. Checked per rekey inside
        // the loop below it would be found after the removals had run and after
        // earlier rekeys had already been taken out of `#live`. `planReconcile`
        // saw this identity live under `fromDeviceId` in the same snapshot, so
        // a miss means the planner and `#live` disagree; skipping it used to
        // let the plugin report a migrate that never landed. Two rekeys naming
        // the same source would put one endpoint under two device ids.
        const rekeys: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[] = [];
        const claimed = new Set<number>();
        for (const { spec, fromDeviceId } of plan.rekey) {
            const fromLive = this.#live.get(fromDeviceId);
            if (fromLive === undefined || claimed.has(fromDeviceId)) {
                throw new ProtocolError(
                    ErrorCode.internal,
                    `cannot rekey accessory identity ${spec.publishedAs} to device ${spec.indigoDeviceId}: ` +
                        `no live endpoint is publishing it under device ${fromDeviceId} (or another rekey already ` +
                        "takes it) — the live set and the plan disagree about who currently drives it",
                );
            }
            claimed.add(fromDeviceId);
            rekeys.push({ spec, fromDeviceId, live: fromLive });
        }

        // Mutation starts here. First re-wire anything a previous pass left with no command watcher
        // (it is reported again below if that still fails), then: the list describes THIS reconcile.
        this.healWiring();
        for (const publishedAs of [...this.#failures.keys()]) {
            const holder = this.deviceIdFor(publishedAs);
            if (this.#unwiredRendered.has(publishedAs) && holder !== undefined && this.#live.get(holder)?.unwired) {
                continue; // still deaf after the re-wire above: it is not "this reconcile's" to forget
            }
            this.clearFailure(publishedAs);
        }
        let mutated = false;
        // For the "one device, or the whole bridge" judgement below.
        let attempted = 0;
        let failed = 0;
        let firstReason: string | undefined;
        let healthChecked = false;
        const fail = (
            about: { indigoDeviceId: number; label: string; role: RoleValue; publishedAs: string },
            stage: FailureStageValue,
            error: unknown,
            liveOverride?: boolean,
        ): void => {
            failed += 1;
            firstReason ??= describeError(error);
            this.recordFailure(about, stage, error, liveOverride);
            if (!healthChecked) {
                healthChecked = true;
                this.assertBridgeHealthy(failed);
            }
        };
        const aboutLive = (indigoDeviceId: number, live: LiveEndpoint) => ({
            indigoDeviceId,
            label: live.label,
            role: live.role,
            publishedAs: live.publishedAs,
        });

        try {
            const removeFailures = await this.removeMany(removals, () => {
                mutated = true;
            });
            const recreating = new Set(recreateOldIds);
            attempted += removedDeviceIds.length;
            for (const [indigoDeviceId, error] of removeFailures) {
                if (recreating.has(indigoDeviceId)) {
                    continue; // reported with its create, below, as `recreate`
                }
                fail(aboutLive(indigoDeviceId, this.#live.get(indigoDeviceId)!), FailureStage.remove, error);
            }
            // Issue #246/ADR-0011 — removals run BEFORE rekeys, and the order
            // is LOAD-BEARING, not cosmetic. When a migrate's target device
            // was previously exported, its OLD identity is in `plan.remove`,
            // and that removal must free the target's `#live` key before any
            // rekey can claim it. Reversed, a rekey's `#live.set()` would
            // overwrite the target's still-live entry — and `removeMany`
            // (which resolves via `#live.get` at execution time) would then
            // close the freshly-migrated endpoint while leaving the target's
            // OLD endpoint an unwatched zombie: still in the Matter tree,
            // no longer in `#live`, unreachable by any command.
            //
            // A rekey touches neither the aggregator's children nor
            // `ConfigurationVersion`, so it does not set `mutated` (unless it
            // has to withdraw the accessory, below).
            //
            // Applied in two phases so a SWAP CYCLE (desired [spec(1,
            // publishedAs indigo-106), spec(106, publishedAs indigo-1)]
            // against live {1: indigo-1, 106: indigo-106} — a shape
            // `parseEndpointSpecs` accepts and a hand-edited `.indiPref` can
            // reach) does not corrupt `#live`. Processing rekeys one at a
            // time would have the first one's `#live.set()` overwrite the
            // entry the second one still needs to read. Phase 1 frees every
            // rekey's `fromDeviceId` key before phase 2 claims any target
            // key, so by the time phase 2 runs every target key is free —
            // unless the identity that held it could not be removed, in which
            // case `rekeyOne`'s occupied-key check fails just that rekey.
            // A rekey whose target key is held by an endpoint that is NOT leaving it (typically one
            // whose removal just failed, or the source of another blocked rekey) cannot land. Decided
            // for the whole batch BEFORE the live map is touched, to a fixed point, so the outcome
            // never depends on the order of `desired`: a rekey is blocked unless the holder of its
            // target is itself the source of a rekey that is not blocked. Blocked rekeys mutate nothing.
            const sources = new Map(rekeys.map(r => [r.fromDeviceId, r]));
            const blocked = new Set<(typeof rekeys)[number]>();
            for (let changed = true; changed; ) {
                changed = false;
                for (const r of rekeys) {
                    const holder = this.#live.get(r.spec.indigoDeviceId);
                    if (blocked.has(r) || holder === undefined) {
                        continue;
                    }
                    const leaving = sources.get(r.spec.indigoDeviceId);
                    if (leaving !== undefined && leaving.live === holder && !blocked.has(leaving)) {
                        continue;
                    }
                    blocked.add(r);
                    changed = true;
                }
            }
            for (const r of rekeys) {
                if (blocked.has(r)) {
                    attempted += 1;
                    const holder = this.#live.get(r.spec.indigoDeviceId)!;
                    fail(
                        r.spec,
                        FailureStage.rekey,
                        new Error(
                            `not re-keyed: device ${r.spec.indigoDeviceId} is still publishing accessory identity ` +
                                `${holder.publishedAs}; the identity stays with device ${r.fromDeviceId}`,
                        ),
                    );
                }
            }
            const moving = rekeys.filter(r => !blocked.has(r));
            for (const { fromDeviceId } of moving) {
                this.#live.delete(fromDeviceId);
            }
            /** Rekeys that landed in this pass: what a later failure may have to roll back. */
            const landed: typeof rekeys = [];
            let processed = 0;
            try {
                for (const r of moving) {
                    const { spec, fromDeviceId, live } = r;
                    processed += 1;
                    attempted += 1;
                    let rekeyError: unknown;
                    try {
                        await this.rekeyOne(fromDeviceId, spec, live);
                    } catch (error) {
                        rekeyError = error;
                    }
                    if (this.#live.get(spec.indigoDeviceId) === live) {
                        // Re-keyed (any error was the trailing update only, and the rekey stands).
                        landed.push(r);
                        if (rekeyError !== undefined) {
                            fail(spec, FailureStage.update, rekeyError);
                        }
                    } else if (rekeyError !== undefined) {
                        const placed = await this.placeBack(r, landed);
                        // Before any `fail()`, which may throw a whole-bridge verdict.
                        mutated ||= placed.outcome === "withdrawn";
                        for (const rolled of placed.rolledBack) {
                            fail(
                                rolled.spec,
                                FailureStage.rekey,
                                new Error(
                                    `rolled back to device ${rolled.fromDeviceId}: accessory identity ` +
                                        `${spec.publishedAs} could not be re-keyed (${describeError(rekeyError)}) and ` +
                                        `needed device ${fromDeviceId}'s key back`,
                                ),
                            );
                        }
                        if (placed.outcome === "restored") {
                            fail(spec, FailureStage.rekey, rekeyError);
                        } else if (placed.outcome === "withdrawn") {
                            fail(
                                spec,
                                FailureStage.rekey,
                                new Error(
                                    `the accessory was withdrawn because it could not be re-keyed (${describeError(rekeyError)}) ` +
                                        "and no rekey in this pass could be rolled back to make room for it; it returns " +
                                        "at the next attach (it loses its room and automations in every ecosystem meanwhile)",
                                ),
                                false,
                            );
                        } else {
                            fail(
                                spec,
                                FailureStage.rekey,
                                new Error(
                                    `could not be re-keyed (${describeError(rekeyError)}) and could not be withdrawn ` +
                                        `(${describeError(placed.closeError)}): the accessory is still published, but the ` +
                                        "node no longer tracks it",
                                ),
                                true,
                            );
                        }
                    }
                }
            } catch (error) {
                // A whole-reconcile verdict thrown from inside this loop: every rekey not yet processed
                // has already left `#live`, so put each back (or withdraw it) rather than leave an
                // endpoint in the tree that the live map does not know.
                for (const r of moving.slice(processed)) {
                    const placed = await this.placeBack(r, landed);
                    mutated ||= placed.outcome === "withdrawn";
                }
                throw error;
            }

            const attemptCreate = async (spec: EndpointSpec, stage: FailureStageValue): Promise<void> => {
                try {
                    const { stateError } = await this.build(spec, false);
                    mutated = true;
                    if (stateError !== undefined) {
                        fail(spec, FailureStage.state, this.stateNotApplied(spec, stateError));
                    }
                } catch (error) {
                    fail(spec, stage, error);
                }
            };
            /** What stops a create: the device's key, or the identity itself, is already published. */
            const blocker = (spec: EndpointSpec): string | undefined => {
                const byDevice = this.#live.get(spec.indigoDeviceId);
                if (byDevice !== undefined) {
                    return `device ${spec.indigoDeviceId} is still publishing accessory identity ${byDevice.publishedAs}`;
                }
                const holder = this.deviceIdFor(spec.publishedAs);
                return holder === undefined
                    ? undefined
                    : `accessory identity ${spec.publishedAs} is still published under device ${holder}`;
            };
            for (const spec of plan.create) {
                attempted += 1;
                const blocked = blocker(spec);
                if (blocked !== undefined) {
                    // Adding a second endpoint would overwrite a live entry (or reuse an
                    // `Endpoint.id`) and leave a zombie in the tree. The failure that left
                    // the blocker standing is on the list under ITS identity.
                    fail(spec, FailureStage.create, new Error(`not created: ${blocked}`));
                    continue;
                }
                await attemptCreate(spec, FailureStage.create);
            }
            for (const [index, spec] of plan.recreate.entries()) {
                attempted += 1;
                const removalError = removeFailures.get(recreateOldIds[index]!);
                if (removalError !== undefined) {
                    // Old endpoint still published: skip the create so the same
                    // `Endpoint.id` is not added twice.
                    fail(spec, FailureStage.recreate, removalError, true);
                    continue;
                }
                const blocked = blocker(spec);
                if (blocked !== undefined) {
                    fail(spec, FailureStage.recreate, new Error(`not recreated: ${blocked}`));
                    continue;
                }
                await attemptCreate(spec, FailureStage.recreate);
            }
            for (const spec of plan.update) {
                attempted += 1;
                try {
                    await this.update(spec);
                } catch (error) {
                    fail(spec, FailureStage.update, error);
                }
            }
            this.noteUnwired();
            // Every operation failing AND nothing published is not "N broken devices": it is a
            // bridge that cannot do anything, and refusing the attach costs no healthy device
            // anything. With any endpoint still live (a rolled-back swap, a blocked migrate, state
            // failures on endpoints that were created) the attach must resolve with its entries, or
            // the plugin stays unattached and those live devices go stale. One device failing alone
            // is still reported as one.
            if (attempted >= 2 && failed === attempted && this.#live.size === 0) {
                throw new ProtocolError(
                    ErrorCode.internal,
                    `all ${attempted} operations failed; first: ${firstReason}`,
                );
            }
            if (failed > 0) {
                this.assertBridgeHealthy(failed);
            }
        } catch (error) {
            // Either a whole-bridge verdict above or something unexpected (every
            // step catches its own failure). A part-applied reconcile still
            // changed the bridged-node set, so controllers still need the nudge.
            this.noteUnwired();
            if (mutated) {
                await this.noteConfigurationChange();
            }
            this.#log(
                `reconcile aborted: live set now ` +
                    `[${[...this.#live.keys()].sort((a, b) => a - b).join(", ")}] ` +
                    `(requested [${desired.map(spec => spec.indigoDeviceId).join(", ")}]): ` +
                    describeErrorWithStack(error),
            );
            throw error;
        }

        // Once, and whatever else failed: an add or a close that succeeded
        // changed what controllers must re-read.
        if (mutated) {
            await this.noteConfigurationChange();
        }
        this.#log(
            `Reconciled endpoints: ${plan.create.length} created, ${plan.update.length} updated, ` +
                `${plan.recreate.length} recreated, ${plan.rekey.length} rekeyed, ${plan.remove.length} removed ` +
                `(${this.#live.size} live${this.#failures.size > 0 ? `, ${this.#failures.size} failed` : ""})`,
        );
    }

    /** Throw the whole reconcile when the failures are the bridge's, not one device's. */
    private assertBridgeHealthy(failures: number): void {
        const problem = this.bridgeProblem();
        if (problem !== undefined) {
            throw new ProtocolError(
                ErrorCode.internal,
                `the bridge cannot take endpoints: ${problem} (${failures} operation(s) had failed)`,
            );
        }
    }

    /** §3.2 — create-or-update, idempotent, `role_change` on a role mismatch. */
    async upsert(spec: EndpointSpec): Promise<UpsertResult> {
        return this.serialize("upsert_endpoint", async () => {
            this.assertSupported(spec.role);
            const existing = this.#live.get(spec.indigoDeviceId);
            if (existing !== undefined) {
                // A watcher a previous pass could not wire is retried before anything else touches the endpoint.
                this.healWiring(existing);
            }
            if (existing === undefined) {
                const claimedBy = this.deviceIdFor(spec.publishedAs);
                if (claimedBy !== undefined) {
                    // Issue #246/ADR-0011 — the transpose of the
                    // `existing.publishedAs !== spec.publishedAs` refusal
                    // below. THIS device is not live, but the identity it
                    // wants IS, under a DIFFERENT device — falling into
                    // `create()` here would `add()` a second endpoint at the
                    // same `Endpoint.id` the aggregator already holds, which
                    // matter.js fails on internally rather than refusing
                    // cleanly. A driving-device change under a stable
                    // identity is a reconcile REKEY (`reconcile.ts`), and only
                    // `attach` — the plugin's migrate flow — is allowed to
                    // make it; `upsert_endpoint` names the door instead of
                    // falling through it.
                    throw new ProtocolError(
                        ErrorCode.roleChange,
                        `accessory identity ${spec.publishedAs} is live on device ${claimedBy}; ` +
                            `upsert_endpoint cannot move it to device ${spec.indigoDeviceId} — a driving-device ` +
                            "change must go through a full attach reconcile (the plugin's migrate flow), not " +
                            "upsert_endpoint",
                    );
                }
                const created = await this.createOrRecord(spec, FailureStage.create);
                await this.noteConfigurationChange();
                return { endpointNumber: Number(created.number) };
            }
            if (existing.publishedAs !== spec.publishedAs) {
                // Issues #219/#240 — `upsert_endpoint` must never silently
                // retire an accessory identity: that is a supersede, and the
                // only path allowed to do it is the plugin's remove-then-add
                // `replace()` (`export_bridge.py`), which sends the two mutations as two
                // separate commands rather than asking this one to move a live
                // endpoint out from under itself.
                throw new ProtocolError(
                    ErrorCode.roleChange,
                    `endpoint ${spec.indigoDeviceId} is published as ${existing.publishedAs}; upsert_endpoint ` +
                        `cannot move it to ${spec.publishedAs} — that is a supersession (issue #240); remove ` +
                        "the old identity and create the new one instead",
                );
            }
            if (existing.role !== spec.role) {
                throw new ProtocolError(
                    ErrorCode.roleChange,
                    `endpoint ${spec.indigoDeviceId} is ${existing.role}; remove and re-add to change role`,
                );
            }
            if (spec.battery && !existing.battery) {
                // Issue #220: PowerSource can only be declared at construction
                // (measured, §0), so a battery GAIN has to go through the same
                // remove-then-add `reconcileNow` uses for a role change — an
                // ordinary `update()` (a plain `endpoint.set()`) cannot add a
                // cluster to a live endpoint. A LOSS is deliberately not
                // symmetric: see `update`'s call into `applyStates`. Loud for
                // the same reason `reconcileNow` is loud about its own
                // recreate: the accessory's name/room MAY not survive in
                // every paired ecosystem.
                this.#log(
                    `Recreating endpoint ${spec.indigoDeviceId}: gained a battery (PowerSource can only be ` +
                        "declared at construction; the accessory's name/room MAY not survive in every ecosystem)",
                );
                try {
                    await this.closeOne(spec.indigoDeviceId, existing);
                } catch (error) {
                    this.recordFailure(spec, FailureStage.recreate, error);
                    throw error;
                }
                try {
                    const created = await this.createOrRecord(spec, FailureStage.recreate);
                    await this.noteConfigurationChange();
                    return { endpointNumber: Number(created.number) };
                } catch (error) {
                    // `closeOne` already succeeded, so the bridged-node set
                    // changed even though `create` never finished: a half-applied
                    // set must not become an invisible one. Skipping the bump here
                    // would leave every paired controller believing the old
                    // accessory still exists.
                    await this.noteConfigurationChange();
                    throw error;
                }
            }
            try {
                await this.update(spec);
            } catch (error) {
                this.recordFailure(spec, FailureStage.update, error);
                if (existing.unwired === true) {
                    this.noteUnwired(existing); // the update failure must not hide that it is deaf
                }
                throw error;
            }
            if (existing.unwired === true) {
                this.noteUnwired(existing); // still not wired: keep saying so
            } else {
                this.clearFailure(spec.publishedAs);
            }
            return { endpointNumber: Number(existing.endpoint.number) };
        });
    }

    /** §3.3 — idempotent removal. The endpoint-number allocation is retained. */
    async remove(indigoDeviceId: number): Promise<RemoveResult> {
        return this.serialize("remove_endpoint", async () => {
            const live = this.#live.get(indigoDeviceId);
            if (live === undefined) {
                // Nothing to remove, but the plugin is saying the device is gone: an entry
                // about it (a failed create, say) is no longer anything to act on.
                this.clearFailuresFor(indigoDeviceId);
                return { removed: false };
            }
            try {
                await this.closeOne(indigoDeviceId, live);
            } catch (error) {
                this.recordFailure(
                    { indigoDeviceId, label: live.label, role: live.role, publishedAs: live.publishedAs },
                    FailureStage.remove,
                    error,
                );
                if (live.unwired === true) {
                    this.noteUnwired(live); // the failed close's restore could not re-wire it either
                }
                throw error;
            }
            this.clearFailuresFor(indigoDeviceId, live.publishedAs);
            await this.noteConfigurationChange();
            return { removed: true };
        });
    }

    /** §3.4 — role-specific state keys, applied as local writes. */
    async setState(indigoDeviceId: number, states: Record<string, unknown>): Promise<void> {
        return this.serialize("set_state", async () => {
            const live = this.require(indigoDeviceId);
            await applyStates(live.endpoint, live.role, states, live.battery, indigoDeviceId);
        });
    }

    /** §3.5 */
    async setReachable(indigoDeviceId: number, reachable: boolean): Promise<void> {
        return this.serialize("set_reachable", async () => {
            const live = this.require(indigoDeviceId);
            await applyReachable(live.endpoint, reachable);
        });
    }

    /** Drop every listener. The endpoints themselves die with the ServerNode. */
    close(): void {
        for (const timer of this.#pendingOffs.values()) {
            clearTimeout(timer);
        }
        this.#pendingOffs.clear();
        for (const live of this.#live.values()) {
            live.unwatch();
        }
        this.#live.clear();
    }

    private require(indigoDeviceId: number): LiveEndpoint {
        const live = this.#live.get(indigoDeviceId);
        if (live === undefined) {
            throw new ProtocolError(
                ErrorCode.unknownDevice,
                `no live endpoint for indigoDeviceId ${indigoDeviceId}`,
            );
        }
        return live;
    }

    private assertSupported(role: RoleValue): void {
        if (!isSupportedRole(role)) {
            throw new ProtocolError(ErrorCode.internal, UNSUPPORTED_ROLE_DETAILS(role));
        }
    }

    /**
     * {@link build}, throwing when the exported state did not land. Only `restore` uses
     * it now: `upsert_endpoint` goes through {@link createOrRecord} and a reconcile
     * through {@link build} itself, both of which record failures.
     */
    private async create(spec: EndpointSpec, restoring = false): Promise<Endpoint> {
        const { endpoint, stateError } = await this.build(spec, restoring);
        if (stateError !== undefined) {
            // The endpoint is in the tree and stays registered, so the
            // bridged-node set HAS changed even though this call throws —
            // and callers' post-create bump only runs on success.
            await this.noteConfigurationChange();
            throw this.stateNotApplied(spec, stateError);
        }
        return endpoint;
    }

    /** {@link create} for `upsert_endpoint`: the outcome lands on the failure list either way (issue #379). */
    private async createOrRecord(spec: EndpointSpec, stage: FailureStageValue): Promise<Endpoint> {
        let built: { endpoint: Endpoint; stateError?: unknown };
        try {
            built = await this.build(spec, false);
        } catch (error) {
            this.recordFailure(spec, stage, error);
            throw error;
        }
        if (built.stateError !== undefined) {
            await this.noteConfigurationChange();
            const error = this.stateNotApplied(spec, built.stateError);
            this.recordFailure(spec, FailureStage.state, error);
            throw error;
        }
        this.clearFailure(spec.publishedAs);
        return built.endpoint;
    }

    /** Close an endpoint that must not stay in the tree; the error to throw carries a failed close too. */
    private async closeAfterFailedAdd(endpoint: Endpoint, error: unknown, what: string): Promise<unknown> {
        try {
            await endpoint.close();
            return error;
        } catch (closeError) {
            return this.withCleanupFailure(error, closeError, what);
        }
    }

    /**
     * The `internal` error for an endpoint that IS live but whose exported state
     * did not land. Says exactly that: a bare matter.js error names neither the
     * device nor that the accessory exists (#355). The plugin matches on
     * {@link STATE_NOT_APPLIED_PHRASE}.
     */
    private stateNotApplied(spec: EndpointSpec, error: unknown): ProtocolError {
        return new ProtocolError(
            ErrorCode.internal,
            `device ${spec.indigoDeviceId} (${spec.role}): ${STATE_NOT_APPLIED_PHRASE} ` +
                `and it may show stale state until the plugin pushes it again: ${describeError(error)}`,
        );
    }

    /**
     * Build, add, wire and register one endpoint. Throws when the endpoint could
     * not be made live: it then ATTEMPTS to take the half-added endpoint back out of
     * the tree, and if that cleanup fails too it says so (node log with stack, and the
     * thrown error's message), because a half-added endpoint keeps its `Endpoint.id`
     * claimed. When it IS live but its exported state did not apply, returns
     * `stateError` instead of throwing, so a reconcile can record that and carry on.
     */
    private async build(
        spec: EndpointSpec,
        restoring: boolean,
    ): Promise<{ endpoint: Endpoint; stateError?: unknown }> {
        const endpoint = createEndpoint(spec, this.options.bridgeIdentity);
        try {
            await this.options.aggregator.add(endpoint);
        } catch (error) {
            // A half-added endpoint would keep its `Endpoint.id` claimed, and
            // the retry of this very device would then fail on it.
            throw await this.closeAfterFailedAdd(endpoint, error, "close the half-added endpoint");
        }
        if (!restoring) {
            // #203 — a fresh export has no countdown. matter.js keeps `onTime`
            // under the endpoint id after an un-export, and the map keeps a
            // marker until the record goes; neither belongs to this endpoint.
            this.clearMarker(spec.publishedAs);
            try {
                await zeroStaleOnTime(endpoint);
            } catch (error) {
                throw await this.closeAfterFailedAdd(endpoint, error, "close the endpoint");
            }
        }
        const wired = hasWiredPowerSource(spec.role, spec.battery);
        if (wired || spec.battery) {
            // #380/#428 — the accessory's own number is only known now. Best-effort: a cosmetic attribute is
            // not worth taking a live accessory out of PartsList (on restore, one that vanishes).
            try {
                await publishPowerSourceEndpointList(endpoint);
            } catch (error) {
                this.#log(
                    `endpoint ${spec.indigoDeviceId} (${spec.role}): could not set the PowerSource's ` +
                        `endpointList (${describeError(error)}); endpointList left empty: the source reads as ` +
                        "powering the whole node. The endpoint stays live.",
                );
            }
        }
        let unwatch: () => void;
        try {
            unwatch = watchCommands(
                endpoint,
                spec,
                this.options.emit,
                this.#log,
                this.countdownHooksFor(spec.publishedAs, spec.indigoDeviceId),
            );
        } catch (error) {
            // The endpoint is already in the Matter tree but will never be in
            // `#live`: take it back out rather than leave an accessory the
            // registry does not know about (the same zombie {@link closeOne}
            // exists to prevent, from the other end).
            throw await this.closeAfterFailedAdd(endpoint, error, "close the endpoint");
        }
        this.#live.set(spec.indigoDeviceId, {
            endpoint, role: spec.role, label: spec.label, battery: spec.battery, wired, publishedAs: spec.publishedAs,
            unwatch,
        });
        this.#log(`Endpoint ${spec.indigoDeviceId} (${spec.role}) added as number ${Number(endpoint.number)}`);
        // #355: the states sent with the export must land. matter.js keeps the
        // persisted attributes of an endpoint id that was merely closed
        // (ADR-0016 deletes our map record, not matter.js's storage), so after
        // un-export -> node restart -> re-export the construction values lose
        // to stale persisted ones, and the plugin has already recorded these
        // states as pushed — nothing would ever correct the accessory.
        // `restore()` passes `{}`, so a restored endpoint is untouched. Goes
        // through `applyStates` like `update()` does: the same locked onOff
        // write (#338), ADR-0017's level retention, and no command events
        // (the push is the plugin telling the node, not an ecosystem write).
        if (Object.keys(spec.states).length > 0) {
            try {
                await applyStates(endpoint, spec.role, spec.states, spec.battery, spec.indigoDeviceId);
            } catch (error) {
                // The endpoint IS live (added, watched, counted) — only the
                // state it was exported with did not land, and the next
                // `update()` retries it.
                return { endpoint, stateError: error };
            }
        }
        return { endpoint };
    }

    /** Label, reachability, CT physical bounds (#293) and state — everything an existing endpoint can change. */
    private async update(spec: EndpointSpec): Promise<void> {
        const live = this.require(spec.indigoDeviceId);
        // Both labels, because {@link applyLabel} writes both: comparing only
        // `nodeLabel` would call an endpoint up to date while its `productLabel`
        // still showed the name from two renames ago.
        const info = live.endpoint.stateOf("bridgedDeviceBasicInformation") as {
            nodeLabel?: string;
            productLabel?: string;
        };
        if (info.nodeLabel !== spec.label || info.productLabel !== spec.label) {
            await applyLabel(live.endpoint, spec.label);
        }
        // Recorded whether or not the write was needed: the cached copy is what
        // `endpoint-map.json` persists (issue #141), and letting it lag behind
        // the cluster would restore yesterday's name after a restart.
        live.label = spec.label;
        await applyReachable(live.endpoint, spec.reachable);
        // #293 — before `applyStates`: a `set_state` in the SAME push that
        // changes bounds must clamp against the NEW bounds, not the ones this
        // endpoint had a moment ago.
        //
        // Caught and logged rather than left to propagate: bounds are
        // advisory (ADR-0014 — "a refused attach takes every export offline
        // over one bad option" applies just as much to a live update as to
        // an attach), and `applyStates` below already clamps CT to the
        // endpoint's LIVE bounds, so continuing with the OLD bounds still
        // in place is safe. Left uncaught, one device's bad bounds would
        // lose that device's own state push and be reported as a failed
        // `update` for an advisory write (and, from `upsert_endpoint`, as an
        // `internal` error).
        try {
            await applyCtBoundsUpdate(live.endpoint, live.role, spec.options, spec.indigoDeviceId);
        } catch (error) {
            this.#log(
                `endpoint ${spec.indigoDeviceId} CT bounds update failed, keeping its previous ` +
                    `bounds: ${describeError(error)}`,
            );
        }
        // `live.battery`, not `spec.battery`: a battery LOSS on `spec` is left
        // alone here (§4.1, monotonic) — the gain case never reaches `update`
        // at all, `upsert`/`reconcileNow` route it to a recreate instead.
        await applyStates(live.endpoint, live.role, spec.states, live.battery, spec.indigoDeviceId);
    }

    /**
     * Issue #246/ADR-0011 — retarget a live identity's driving device without
     * adding, removing, or reallocating its `Endpoint`.
     *
     * Called only from `reconcileNow`'s phase 2, on a `live` entry phase 1
     * has ALREADY removed from `#live` under `fromDeviceId` — this method's
     * job is putting it back, under `spec.indigoDeviceId`, re-wired. The
     * command sink is re-watched under the SAME `Endpoint.id`
     * (`spec.publishedAs` is unchanged — that is what makes this a rekey and
     * not a `recreate`) so a `command` event raised a moment later is
     * attributed to the device that will actually receive it, not the one
     * that used to. Role and `publishedAs` are carried over from the live
     * entry untouched (the planner only reaches this bucket when both
     * already match `spec`); battery likewise, for the same monotonic reason
     * {@link update} leaves it alone. Label/reachable/state ARE applied
     * fresh, via `update` — a genuine, subscribable attribute write (a value
     * mismatch between the old and new device is visible at migrate time,
     * the same as any other `set_state`) — chosen over duplicating its three
     * lines because after the re-key `require(spec.indigoDeviceId)` resolves
     * to exactly this entry.
     *
     * **The occupied-key check is a real, reachable branch** (issue #379). Normally
     * `spec.indigoDeviceId` is free by now: removals ran before any rekey
     * (`reconcileNow`), phase 1 already vacated every rekey's `fromDeviceId`, and
     * `parseEndpointSpecs` refuses the same device id twice in one `desired` set.
     * But a removal can FAIL: when the target device's old identity would not close, its
     * key is still taken. Throw rather than let `#live.set()` silently overwrite the
     * occupant, which is the exact swap-cycle corruption issue #246 exists to fix.
     *
     * **Restore-on-failure, matching {@link closeOne}'s order.** If re-watching
     * throws, the OLD watcher (the one `fromDeviceId` used) is re-wired BEFORE this
     * throws, for the same reason `closeOne` does it. This method never touches the
     * `#live` map on failure: the caller (`reconcileNow`) puts `live` back under
     * `fromDeviceId` only when that key is still free, and otherwise withdraws the
     * accessory, because an endpoint no device id can track must not stay in the tree.
     *
     * **A failure of the trailing `update` leaves the rekey APPLIED**: `live` is already
     * under `spec.indigoDeviceId` and wired to it, and the caller can tell by looking at
     * `#live`. Only the label/reachable/state write did not land.
     *
     * Nothing here creates, closes, or reallocates an `Endpoint` — the whole
     * point. `reconcileNow` therefore does not set `mutated` for a rekey and
     * does not bump `ConfigurationVersion` on its account: no paired ecosystem
     * has anything to re-read.
     */
    private async rekeyOne(fromDeviceId: number, spec: EndpointSpec, live: LiveEndpoint): Promise<void> {
        if (this.#live.has(spec.indigoDeviceId)) {
            throw new ProtocolError(
                ErrorCode.internal,
                `cannot rekey accessory identity ${spec.publishedAs} from device ${fromDeviceId} to device ` +
                    `${spec.indigoDeviceId}: device ${spec.indigoDeviceId} already has a live endpoint — the ` +
                    "plan and the live set disagree about who is free to take this identity",
            );
        }
        try {
            this.rewatchUnder(live, spec.indigoDeviceId);
        } catch (error) {
            // Restore first, log, THEN throw — closeOne's order, so a caller
            // that sees `internal` can retry against a registry that still
            // knows this endpoint, under the device id it drove before this
            // rekey was ever attempted. If even that wiring fails the endpoint is
            // left `unwired`, which the reconcile reports and retries.
            try {
                this.rewatchUnder(live, fromDeviceId);
            } catch (restoreError) {
                this.#log(
                    `Endpoint ${fromDeviceId}: could not re-wire its original command watcher either, so its ` +
                        `commands reach nobody until it is re-wired: ${describeErrorWithStack(restoreError)}`,
                );
            }
            this.#log(
                `Endpoint ${fromDeviceId} failed to re-key to device ${spec.indigoDeviceId} for accessory ` +
                    `identity ${spec.publishedAs}; watcher restored under device ${fromDeviceId}: ` +
                    describeErrorWithStack(error),
            );
            throw new ProtocolError(
                ErrorCode.internal,
                `endpoint ${fromDeviceId} failed to re-key to device ${spec.indigoDeviceId}: ${describeError(error)}`,
            );
        }
        this.#live.set(spec.indigoDeviceId, live);
        // Resolves `spec.indigoDeviceId` — the entry moved above.
        await this.update(spec);
        this.#log(
            `Endpoint ${spec.indigoDeviceId} now drives accessory identity ${spec.publishedAs} (number ` +
                `${Number(live.endpoint.number)}), replacing device ${fromDeviceId}. Nothing changed on the ` +
                "wire — no paired ecosystem sees any change (issue #246 migrate).",
        );
    }

    /** Re-wire a live endpoint's command watcher under `indigoDeviceId`. Throws if the wiring does (`unwired` stays set). */
    private rewatchUnder(live: LiveEndpoint, indigoDeviceId: number): void {
        live.unwatch();
        live.unwired = true;
        live.unwatch = watchCommands(
            live.endpoint,
            { indigoDeviceId, role: live.role, publishedAs: live.publishedAs },
            this.options.emit,
            this.#log,
            this.countdownHooksFor(live.publishedAs, indigoDeviceId),
        );
        live.unwired = false;
    }

    /** Try to re-wire every tracked endpoint whose watcher is not wired (the touched one only, if given). */
    private healWiring(only?: LiveEndpoint): void {
        for (const [indigoDeviceId, live] of this.#live) {
            if (live.unwired !== true || (only !== undefined && live !== only)) {
                continue;
            }
            try {
                this.rewatchUnder(live, indigoDeviceId);
                this.#log(`Endpoint ${indigoDeviceId} (${live.publishedAs}): its command watcher is wired again`);
            } catch (error) {
                this.#log(
                    `Endpoint ${indigoDeviceId} (${live.publishedAs}): its command watcher still cannot be wired: ` +
                        describeErrorWithStack(error),
                );
            }
        }
    }

    /**
     * Put an entry on the failure list for every tracked endpoint whose command watcher is not wired
     * (only `only`, if given): it is published, but taps on it reach nobody, and nothing else would
     * say so. Not counted as an operation failure. The entry says "unwired" and keeps the EARLIEST
     * other reason for the identity as one "(after: ...)", never chained, so calling this again is
     * idempotent: same text, and no warning raised again when nothing changed.
     */
    private noteUnwired(only?: LiveEndpoint): void {
        for (const [indigoDeviceId, live] of this.#live) {
            if (live.unwired !== true || (only !== undefined && live !== only)) {
                continue;
            }
            const pub = live.publishedAs;
            const earlier = this.#failures.get(pub);
            const rendered = this.#unwiredRendered.get(pub);
            // An entry that is not the one we wrote is a new failure: it becomes the reason to keep.
            const base = earlier !== undefined && earlier.reason !== rendered?.text ? earlier.reason : rendered?.base;
            const text =
                "the accessory is published, but its command watcher is not wired, so its commands do not " +
                "reach Indigo until it is re-wired (it is retried at every attach)" +
                (base === undefined ? "" : ` (after: ${base})`);
            if (
                earlier !== undefined &&
                earlier.reason === text &&
                earlier.live &&
                earlier.indigoDeviceId === indigoDeviceId &&
                earlier.stage === FailureStage.rekey
            ) {
                this.#unwiredRendered.set(pub, { base, text });
                continue;
            }
            this.recordFailure(
                { indigoDeviceId, label: live.label, role: live.role, publishedAs: pub },
                FailureStage.rekey,
                new Error(text),
                true,
            );
            this.#unwiredRendered.set(pub, { base, text });
        }
    }

    /**
     * The rekeys that landed in this pass that would have to be rolled back, innermost first, to make
     * `key` free; `undefined` if that is impossible (a holder that is not a landed rekey, or too deep).
     * Pure: decided BEFORE anything is re-wired, so a chain that cannot be undone disturbs nothing.
     */
    private planRollbacks(
        key: number,
        landed: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[],
        budget: { left: number },
    ): { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[] | undefined {
        const holder = this.#live.get(key);
        if (holder === undefined) {
            return [];
        }
        const rekey = landed.find(r => r.live === holder && r.spec.indigoDeviceId === key);
        if (rekey === undefined || budget.left <= 0) {
            return undefined;
        }
        budget.left -= 1;
        const inner = this.planRollbacks(rekey.fromDeviceId, landed, budget);
        return inner === undefined ? undefined : [...inner, rekey];
    }

    /**
     * Make `key` free in `#live` WITHOUT destroying anything: if a rekey that landed in this pass
     * holds it, roll that rekey back to its own source key (first freeing that key the same way).
     * The whole chain is checked ({@link planRollbacks}) before any endpoint is re-wired, so a chain
     * that cannot be undone leaves everything as it was. A re-wiring that fails PART-WAY cannot be
     * predicted: the endpoint is re-wired where it was (marked `unwired` if that fails too, which
     * {@link noteUnwired} then reports), rollbacks already done stay done and are returned in
     * `rolledBack` for the caller to report, and the result is false. Withdrawing an accessory therefore
     * needs two independent wiring failures in one pass.
     */
    private freeKey(
        key: number,
        landed: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[],
        rolledBack: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[],
        budget: { left: number },
    ): boolean {
        const plan = this.planRollbacks(key, landed, budget);
        if (plan === undefined) {
            return false;
        }
        for (const rekey of plan) {
            const at = rekey.spec.indigoDeviceId;
            try {
                this.rewatchUnder(rekey.live, rekey.fromDeviceId);
            } catch (error) {
                this.#log(
                    `Endpoint ${at}: rolling its rekey back to device ${rekey.fromDeviceId} failed: ` +
                        describeErrorWithStack(error),
                );
                try {
                    this.rewatchUnder(rekey.live, at);
                } catch (restoreError) {
                    this.#log(
                        `Endpoint ${at}: could not re-wire its watcher where it was either: ` +
                            describeErrorWithStack(restoreError),
                    );
                }
                return false;
            }
            this.#live.delete(at);
            this.#live.set(rekey.fromDeviceId, rekey.live);
            landed.splice(landed.indexOf(rekey), 1);
            rolledBack.push(rekey);
        }
        return true;
    }

    /**
     * Track a rekey's endpoint under the device it drove before, because the rekey did not land.
     * If that key is held by a rekey that landed in this pass, that rekey is rolled back first
     * (ADR-0011: a rekey closes nothing). Only when no rollback can make room is the endpoint
     * withdrawn through {@link closeOne}, the same teardown an un-export uses, because an endpoint
     * no device id tracks must not stay in the tree; that costs the accessory its room and
     * automations in every ecosystem even though its number returns.
     */
    private async placeBack(
        rekey: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint },
        landed: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[],
    ): Promise<{
        outcome: "restored" | "withdrawn" | "untracked";
        rolledBack: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[];
        closeError?: unknown;
    }> {
        const rolledBack: { spec: EndpointSpec; fromDeviceId: number; live: LiveEndpoint }[] = [];
        if (this.freeKey(rekey.fromDeviceId, landed, rolledBack, { left: landed.length })) {
            this.#live.set(rekey.fromDeviceId, rekey.live);
            return { outcome: "restored", rolledBack };
        }
        try {
            await this.closeOne(rekey.fromDeviceId, rekey.live);
            return { outcome: "withdrawn", rolledBack };
        } catch (closeError) {
            this.#log(
                `Endpoint ${rekey.fromDeviceId} could not be put back and could not be withdrawn: ` +
                    describeErrorWithStack(closeError),
            );
            return { outcome: "untracked", rolledBack, closeError };
        }
    }

    /**
     * Close one endpoint and, only if that worked, forget it.
     *
     * The order is the whole point. Evicting first and closing after means a
     * throwing `close()` leaves an accessory that is still in the Matter tree
     * and still visible in every paired ecosystem, but that the registry denies
     * exists: taps on it produce no `command` events, and the plugin's retry
     * gets `{removed: false}` — a §3.3-idempotent *success* — so nothing ever
     * reports the zombie. Closing first makes the failure a failure: the entry
     * stays, its listeners are put back, and the plugin sees `internal` on a
     * call it can honestly retry (inside a reconcile it sees a `remove` entry in
     * `failedEndpoints` instead, issue #379).
     *
     * The entry is deleted only if it is still THIS endpoint's: `reconcileNow` also
     * calls this to withdraw a rekeyed endpoint that is no longer in the map under
     * `indigoDeviceId`, where that key may by now belong to someone else.
     */
    private async closeOne(indigoDeviceId: number, live: LiveEndpoint): Promise<void> {
        // Unwatch first so a close-time attribute change cannot emit a command
        // for an endpoint on its way out; restored below if the close fails.
        live.unwatch();
        try {
            await live.endpoint.close();
        } catch (error) {
            try {
                this.rewatchUnder(live, indigoDeviceId);
            } catch (restoreError) {
                this.#log(
                    `Endpoint ${indigoDeviceId}: could not re-wire its command watcher after the failed close ` +
                        `either: ${describeErrorWithStack(restoreError)}`,
                );
            }
            this.#log(
                `Endpoint ${indigoDeviceId} failed to close; registry and Matter tree may disagree: ` +
                    describeErrorWithStack(error),
            );
            throw new ProtocolError(
                ErrorCode.internal,
                `endpoint ${indigoDeviceId} failed to close: ${describeError(error)}`,
            );
        }
        if (this.#live.get(indigoDeviceId) === live) {
            this.#live.delete(indigoDeviceId);
        }
        // The marker dies with the endpoint (#203); a re-export starts clean.
        this.clearMarker(live.publishedAs);
        this.options.warn?.(`countdown:${live.publishedAs}`, undefined);
        this.#log(`Endpoint ${indigoDeviceId} removed`);
    }

    /**
     * PRD §5.3: ~100ms apart, so each removal is its own subscription update.
     *
     * A failed close does not stop the batch (issue #379): {@link closeOne}
     * restored the watcher and kept the entry, so the endpoint is still
     * published and the later removals are independent of it. The failures come
     * back keyed on device id for `reconcile` to classify; `onRemoved` counts the
     * ones that worked.
     */
    private async removeMany(
        indigoDeviceIds: readonly number[],
        onRemoved: () => void,
    ): Promise<Map<number, unknown>> {
        const failures = new Map<number, unknown>();
        for (const [index, indigoDeviceId] of indigoDeviceIds.entries()) {
            const live = this.#live.get(indigoDeviceId);
            if (live === undefined) {
                continue;
            }
            try {
                await this.closeOne(indigoDeviceId, live);
                onRemoved();
            } catch (error) {
                // `closeOne` restored the watcher and kept the entry: the
                // endpoint is still published, so the rest of the batch goes on.
                failures.set(indigoDeviceId, error);
            }
            if (index < indigoDeviceIds.length - 1 && this.#pacingMs > 0) {
                await new Promise(resolve => setTimeout(resolve, this.#pacingMs));
            }
        }
        return failures;
    }

    private async noteConfigurationChange(): Promise<void> {
        try {
            await this.options.onConfigurationChange?.();
        } catch (error) {
            // A ConfigurationVersion bump is a hint to controllers, not a
            // correctness requirement: failing the whole command over it would
            // turn a cosmetic problem into a broken export.
            this.#log(`Could not bump ConfigurationVersion: ${String(error)}`);
        }
    }
}
